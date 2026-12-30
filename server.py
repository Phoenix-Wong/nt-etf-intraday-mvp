import argparse
import json
import logging
import math
import os
import re
import signal
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import analyzer as a
import db
import fetcher
import summary as sm
from config import POOL, ROOT, TZ

CACHE = ROOT/'data'/'history.json'
DATE_RE = re.compile(r'\A\d{4}-\d{2}-\d{2}\Z')


def summary_quality(item):
    if not item or not item.get('is_final'):
        return (-1, -1, -1)
    comp = item.get('completeness') or {}
    return (
        comp.get('bars_full_count', 0),
        comp.get('official_close_count', 0),
        1 if comp.get('snapshot_count', 0) > 0 else 0,
    )


def summary_meta(item):
    if not item:
        return None
    comp = item.get('completeness')
    comp_status = comp.get('status') if isinstance(comp,dict) else comp
    return dict(trade_date=item.get('trade_date'),generated_at=item.get('generated_at'),
                is_final=bool(item.get('is_final')),completeness=comp_status,
                headline=item.get('headline',''),t1_verified_at=item.get('t1_verified_at'))


def now():
    return datetime.now(TZ)


def status(dt):
    hm = dt.strftime('%H:%M')
    if dt.weekday()>=5 or hm >= '15:00':
        return '已收盘'
    if hm < '09:30':
        return '盘前'
    return '午休' if '11:30' <= hm < '13:00' else '交易中'


def curve(target,state):
    snap,bases,bars,t = state
    rows = [r for r in snap['etfs'] if r['code']==target or
            (not r['is_control'] and target=='index:'+r['index'])]
    if not rows:
        raise ValueError
    codes = [r['code'] for r in rows]
    t = max((r.get('minute',t) for r in rows if r.get('cum_amt') is not None),default=t)
    quote_time = max((r.get('quote_time','') for r in rows),default='') or snap['quote_time']
    observed = {}
    for r in db.premiums(snap['trade_date']):
        if r['code'] in codes:
            m = a.minute(r['ts_hm'])
            observed.setdefault(math.ceil(m/5)*5,{})[r['code']] = r
    points = []
    cumulative = 0
    for slot in [0,*a.SLOTS]:
        live = slot>0 and slot-5<t<=slot
        mm = t if live else slot
        ref = a.total(a.interpolate(bases.get(c),mm) for c in codes)
        bar_ref = a.total(bases[c][slot][1] if bases.get(c) else None for c in codes) if slot else 0
        delta = prem = None
        amt = 0 if not slot else None
        if live:
            amt = a.total(r['cum_amt'] for r in rows)
            if all('base_cum_amt' in r for r in rows):
                ref = a.total(r['base_cum_amt'] for r in rows)
            delta = amt-cumulative if None not in (amt,cumulative) and amt>=cumulative else None
            prem = a.weighted(rows,'iopv_prem_pct')
        elif 0<slot<=t:
            delta = a.total(bars.get(c,{}).get(slot) for c in codes)
            cumulative = amt = a.total([cumulative,delta])
        if prem is None and slot<=math.ceil(t/5)*5:
            prem = a.weighted(observed.get(slot,{}).values(),'iopv_prem_pct')
        points.append(dict(slot_mm=slot,minute=mm,time=quote_time if live else a.clock(slot),
                           base_cum_amt=ref,cum_amt=amt,cum_multiple=a.ratio(amt,ref),
                           bar_amt=delta,median_bar_amt=bar_ref,iopv_prem_pct=prem))
        if live and mm<slot:
            points.append(dict(slot_mm=slot,minute=slot,time=a.clock(slot),
                base_cum_amt=a.total(a.interpolate(bases.get(c),slot) for c in codes),
                cum_amt=None,cum_multiple=None,bar_amt=None,median_bar_amt=bar_ref,iopv_prem_pct=None))
    return dict(target=target,trade_date=snap['trade_date'],points=points)


def load_history():
    if not CACHE.exists():
        return {}
    try:
        raw = json.loads(CACHE.read_text())
    except (ValueError,OSError):
        return {}
    # 旧版缓存没有收柱确认依据，首次升级从行情源重新建立。
    if not isinstance(raw,dict) or raw.get('version')!=2 or not isinstance(raw.get('closed'),dict):
        return {}
    history = {}
    cutoff = now()
    for code,days in raw['closed'].items():
        if code not in POOL or not isinstance(days,dict):
            continue
        for date,values in days.items():
            try:
                day = datetime.strptime(date,'%Y-%m-%d')
            except ValueError:
                continue
            if day.weekday()>=5 or day.date().isoformat()!=date or not isinstance(values,dict):
                continue
            bars = {k:values[str(k)] for k in a.SLOTS if a.valid_amount(values.get(str(k)))
                    and date+' '+a.clock(k)<cutoff.strftime('%Y-%m-%d %H:%M:%S')}
            if bars:
                history.setdefault(code,{})[date] = bars
    return history


def prepare_quotes(quotes,latest,dt):
    prepared = {}
    for c,raw in quotes.items():
        q = raw.copy()
        ts = q.pop('ts')
        if ts.date()!=latest.date():
            continue
        hm = ts.strftime('%H:%M:%S')
        stale = ((latest-ts).total_seconds()>90 or
                 (a.phase(dt)=='continuous' and (dt-ts).total_seconds()>90))
        official = not stale and a.official(ts,dt)
        prepared[c] = dict(q,quote_time=hm,minute=0 if hm<'09:30:00' else a.minute(hm),
                           stale=stale,official=official,eligible=official)
    return prepared


def historical_quotes(bars):
    quotes = {}
    for c,values in bars.items():
        last = 0
        for slot in a.SLOTS:
            if slot not in values:
                break
            last = slot
        if last:
            quotes[c] = dict(cum_amt=sum(values[k] for k in range(5,last+1,5)),source='历史K线',
                             minute=last,quote_time=a.clock(last)+':00',eligible=False,official=False)
    return quotes


def share_summary(items):
    if items:
        return dict(trade_date=items[0]['trade_date'],previous_date=items[0].get('previous_date'),
                    count=len(items),items=items,delta_shares=sum(i['delta_shares'] for i in items))


class Monitor:
    def __init__(self,interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.stop_event = threading.Event()
        self.force = self.rebuilding = False
        self.last = self.last_rebuild = -math.inf
        self.t1 = share_summary(db.latest_shares())
        self.t1_status = 'pending'
        self.t1_thread = None
        self.retry_at = 0
        self.check_day = None
        self.history = load_history()
        self.has_realtime_snapshot = False
        rows,groups = a.analyze({}, {}, {}, 240)
        self.state = (dict(updated_at=None,trade_date='',quote_time='',market_status='加载中',
            interval=interval,baseline_days=0,data_sources_health={},indices=groups,etfs=rows,
            alerts=db.alerts(),stale=True),{},{},240)
        self.last_slot = None
        self.missing = set()
        self.summary_lock = threading.Lock()
        recent = db.list_summaries(1)
        self.latest_summary = summary_meta(recent[0]) if recent else None

    def get_latest_summary_meta(self):
        with self.summary_lock:
            return dict(self.latest_summary) if self.latest_summary else None

    def _refresh_latest_summary_locked(self):
        recent = db.list_summaries(1)
        self.latest_summary = summary_meta(recent[0]) if recent else None

    def _build_summary_from_state(self,state=None,is_final=False,dt=None):
        snap,bases,bars,_t = state if state is not None else self.state
        date = snap.get('trade_date')
        if not date or not snap.get('etfs'):
            return None
        if not any(r.get('cum_amt') is not None for r in snap['etfs']):
            return None
        dt = dt or now()
        return sm.build_summary(
            date,snap['etfs'],snap['indices'],bases,bars,
            db.snapshots_for_date(date),db.alerts_for_date(date),db.shares_for_date(date),
            is_final=is_final,generated_at=dt.strftime('%Y-%m-%d %H:%M:%S'),
            quote_time=snap.get('quote_time',''))

    def _maybe_save_close_summary(self,date,dt,latest,stale,rows,groups,bases,bars,hm,force):
        if not date:
            return
        bars_full = sum(1 for c in sm.CORE_CODES if len(bars.get(c,{}))==48)
        core_close = sum(1 for r in rows if not r['is_control'] and r.get('official')
                         and (r.get('quote_time') or '')>='15:00:00')
        ctrl_close = sum(1 for r in rows if r['is_control'] and r.get('official')
                         and (r.get('quote_time') or '')>='15:00:00')
        all_official_close = (core_close==len(sm.CORE_CODES) and ctrl_close==len(sm.CONTROL_CODES))
        close_live = (bool(latest) and not stale and a.phase(dt)=='close' and a.phase(latest)=='close'
                      and (all_official_close or (core_close>0 and dt.strftime('%H:%M')>='15:02')))
        close_hist = (not latest) and bars_full==len(sm.CORE_CODES)
        if not (close_live or close_hist):
            return
        with self.summary_lock:
            existing = db.load_summary(date)
            item = sm.build_summary(
                date,rows,groups,bases,bars,
                db.snapshots_for_date(date),db.alerts_for_date(date),db.shares_for_date(date),
                is_final=True,generated_at=dt.strftime('%Y-%m-%d %H:%M:%S'),quote_time=hm)
            if existing and existing.get('is_final') and not force:
                if summary_quality(item)<=summary_quality(existing):
                    return
            db.save_summary(item)
            self._refresh_latest_summary_locked()
            logging.info('生成收盘总结 %s (%s)',date,item['completeness']['status'])

    def generate_summary(self):
        state = self.state
        snap,bases,bars,_t = state
        date = snap.get('trade_date')
        if not date:
            return None
        dt = now()
        rows = snap.get('etfs') or []
        bars_full = sum(1 for c in sm.CORE_CODES if len(bars.get(c,{}))==48)
        core_close = sum(1 for r in rows if not r['is_control'] and r.get('official')
                         and (r.get('quote_time') or '')>='15:00:00')
        live_close_ok = (not snap.get('stale') and a.phase(dt)=='close'
                         and (snap.get('quote_time') or '')>='15:00:00' and core_close>0)
        hist_close_ok = bars_full==len(sm.CORE_CODES)
        can_finalize = live_close_ok or hist_close_ok
        with self.summary_lock:
            existing = db.load_summary(date)
            item = self._build_summary_from_state(state=state,is_final=can_finalize,dt=dt)
            if not item:
                return existing
            if not can_finalize:
                return item
            if existing and existing.get('is_final'):
                if snap.get('stale') or summary_quality(item)<summary_quality(existing):
                    return existing
            db.save_summary(item)
            self._refresh_latest_summary_locked()
            return item

    def trigger(self,force):
        with self.lock:
            stamp = time.monotonic()
            if force:
                if self.force or self.rebuilding or stamp-self.last_rebuild<15:
                    return False
                self.last_rebuild = stamp
                self.force = True
            elif stamp-self.last<3:
                return False
            else:
                self.last = stamp
            self.event.set()
            return True

    def run(self):
        while not self.stop_event.is_set():
            with self.lock:
                self.rebuilding,self.force = self.force,False
                self.event.clear()
            try:
                self.update(self.rebuilding)
            except InterruptedError:
                if self.stop_event.is_set():
                    break
            except Exception:
                logging.exception('刷新失败')
                snap,*rest = self.state
                self.state = (dict(snap,stale=True,market_status='刷新失败'),*rest)
            finally:
                with self.lock:
                    self.rebuilding = False
            if not self.stop_event.is_set():
                self.event.wait(self.interval)

    def schedule_shares(self,day,quotes):
        if self.stop_event.is_set() or (self.t1_thread and self.t1_thread.is_alive()):
            return
        if self.check_day==day and (self.t1_status=='ok' or time.monotonic()<self.retry_at):
            return
        self.check_day = day
        self.t1_status = 'pending'
        self.t1_thread = threading.Thread(target=self.check_shares,args=(day,quotes),daemon=True)
        self.t1_thread.start()

    def check_shares(self,day,quotes):
        try:
            items = fetcher.shares(day)
            if items and not self.stop_event.is_set():
                for item in items:
                    price = quotes.get(item['code'],{}).get('prev_close')
                    item['est_flow_yi'] = item['delta_shares']*price/1e8 if price else None
                db.save_shares(items,now().isoformat())
                self.t1 = share_summary(items)
                self.t1_status = 'ok'
                t1_date = items[0].get('trade_date')
                if t1_date:
                    with self.summary_lock:
                        existing = db.load_summary(t1_date)
                        if existing:
                            verified = sm.apply_t1_verification(
                                existing,db.shares_for_date(t1_date),
                                verified_at=now().strftime('%Y-%m-%d %H:%M:%S'))
                            db.save_summary(verified)
                            self._refresh_latest_summary_locked()
                            logging.info('回填 T+1 份额复核 %s (%s)',t1_date,verified['t1_verification']['verdict'])
                return
        except Exception:
            logging.exception('份额复核失败')
        self.retry_at = time.monotonic()+300
        self.t1_status = 'failed_retry'

    def update(self,force):
        dt = now()
        key = (dt.date(),int(a.minute(dt.strftime('%H:%M'))//5),status(dt))
        codes = list(POOL) if force or key!=self.last_slot else list(self.missing)
        if codes:
            short = not force and self.last_slot and self.last_slot[0]==dt.date() and all(
                self.state[1].get(c) and self.state[1][c][5][2]==20 for c in codes)
            fresh = fetcher.histories(codes,bool(short))
            if self.stop_event.is_set():
                return
            self.missing = {c for c in codes if not fresh.get(c)}
            for c,days in fresh.items():
                if days:
                    cached = self.history.setdefault(c,{})
                    for day,values in days.items():
                        # 二次把关，防止跨窗请求把尚未收完的槽写回持久缓存。
                        closed = {k:v for k,v in values.items() if k in a.SLOTS and a.valid_amount(v)
                                  and day+' '+a.clock(k)<dt.strftime('%Y-%m-%d %H:%M:%S')}
                        if closed:
                            cached.setdefault(day,{}).update(closed)
                    self.history[c] = dict(sorted(cached.items())[-24:])
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE.with_suffix('.tmp')
            tmp.write_text(json.dumps(dict(version=2,closed=self.history),allow_nan=False))
            tmp.replace(CACHE)
            self.last_slot = key
        quotes,health = fetcher.realtime()
        dt = now()
        if self.stop_event.is_set():
            return
        self.schedule_shares(dt.date(),quotes)
        health.update(history=len(POOL)-len(self.missing),iopv=sum(bool(q.get('iopv')) for q in quotes.values()))
        latest = max((q['ts'] for q in quotes.values()),default=None)
        if not latest and self.has_realtime_snapshot:
            snap,*rest = self.state
            self.state = (dict(snap,stale=True,data_sources_health=health,market_status='行情中断'),*rest)
            return
        date = latest.date().isoformat() if latest else max((d for v in self.history.values() for d in v),default='')
        # 发布的字典独立于下一轮会原地更新的缓存。
        bars = {c:days.get(date,{}).copy() for c,days in self.history.items()}
        quotes = prepare_quotes(quotes,latest,dt) if latest else historical_quotes(bars)
        if not quotes:
            self.state = (dict(self.state[0],market_status='数据不可用',data_sources_health=health),{}, {},240)
            return
        hm = max(q['quote_time'] for q in quotes.values())
        t = max(q['minute'] for q in quotes.values())
        if latest:
            close_tail = (a.phase(dt)=='close' and a.phase(latest)=='close'
                          and dt.strftime('%H:%M')<'15:20')
            for c,q in quotes.items():
                end = math.ceil(q['minute']/5)*5
                needed = range(5,241,5) if close_tail else range(5,end,5)
                if any(k not in bars.get(c,{}) for k in needed):
                    self.missing.add(c)
        if codes or date!=self.state[0]['trade_date']:
            bases = {c:b for c,b in db.load_base(date).items() if len(b)==48}
            for c,days in self.history.items():
                base = a.baseline(days,date)
                if base and (force or not bases.get(c) or base[5][2]>=bases[c][5][2]):
                    bases[c] = base
            db.save_base(bases,date)
        else:
            bases = self.state[1]
        rows,groups = a.analyze(quotes,bases,bars,t)
        stale = not latest or (dt.date()!=latest.date() or
                (a.phase(dt)=='continuous' and (dt-latest).total_seconds()>90) or
                (a.phase(dt)=='close' and a.phase(latest)!='close'))
        for group in groups:
            group['official'] = group['eligible']
        if latest and any(r.get('official') for r in rows):
            db.record(date,hm,rows,groups)
        self._maybe_save_close_summary(date,dt,latest,stale,rows,groups,bases,bars,hm,force)
        snap = dict(updated_at=dt.strftime('%Y-%m-%d %H:%M:%S'),market_status=status(dt),
            quote_time=hm,trade_date=date,interval=self.interval,stale=stale,
            baseline_days=min(r['sample_days'] for r in rows),data_sources_health=health,
            indices=groups,etfs=rows,alerts=db.alerts())
        self.state = (snap,bases,bars,t)
        self.has_realtime_snapshot = bool(latest)
        logging.info('行情 %s %s 来源 %s 基准 %s 日',date,hm,health,snap['baseline_days'])


class Handler(BaseHTTPRequestHandler):
    def send(self,data,code=200,content_type=None,headers=None):
        raw = isinstance(data,bytes)
        body = data if raw else json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        ctype = content_type or (('text/html' if raw else 'application/json')+'; charset=utf-8')
        self.send_response(code)
        self.send_header('Content-Type',ctype)
        self.send_header('Cache-Control','no-store')
        if headers:
            for k,v in headers.items():
                self.send_header(k,v)
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path=='/healthz':
            return self.send({'status':'ok'})
        m = self.server.monitor
        if url.path=='/':
            return self.send((ROOT/'static/index.html').read_bytes())
        if url.path=='/api/snapshot':
            return self.send(dict(m.state[0],t1_summary=m.t1,t1_status=m.t1_status,
                latest_summary=m.get_latest_summary_meta(),thresholds=dict(
                cum=a.CUM_THRESHOLD,pulse=a.PULSE_THRESHOLD,spread=a.SPREAD_THRESHOLD,score=a.SCORE_THRESHOLD)))
        if url.path=='/api/curve':
            try:
                return self.send(curve(parse_qs(url.query).get('target',['index:CSI300'])[0],m.state))
            except ValueError:
                return self.send({'error':'未知标的'},400)
        if url.path=='/api/summaries':
            return self.send({'items':db.list_summaries(30)})
        if url.path=='/api/summary':
            params = parse_qs(url.query)
            date = params.get('date',[''])[0].strip()
            live = params.get('live',[''])[0]=='1'
            fmt = params.get('format',['json'])[0].strip().lower()
            download = params.get('download',[''])[0]=='1'
            if date and not DATE_RE.match(date):
                return self.send({'error':'日期格式应为 YYYY-MM-DD'},400)
            if fmt not in ('json','md'):
                return self.send({'error':'不支持的导出格式'},400)
            item = None
            if live:
                item = m._build_summary_from_state(is_final=False)
            elif date:
                item = db.load_summary(date)
                if not item and date==m.state[0].get('trade_date'):
                    item = m._build_summary_from_state(is_final=False)
            else:
                item = db.load_summary() or m._build_summary_from_state(is_final=False)
            if not item:
                return self.send({'error':'暂无收盘总结'},404)
            if fmt=='md':
                md = sm.render_markdown(item).encode('utf-8')
                extra = {}
                tdate = item.get('trade_date')
                if download and isinstance(tdate,str) and DATE_RE.match(tdate):
                    extra['Content-Disposition'] = f'attachment; filename="etf-summary-{tdate}.md"'
                return self.send(md,200,content_type='text/markdown; charset=utf-8',headers=extra)
            return self.send(item)
        self.send({'error':'路径不存在'},404)

    def do_POST(self):
        if self.headers.get('Sec-Fetch-Site')=='cross-site':
            return self.send({'error':'禁止跨站操作'},403)
        if self.path=='/api/summary/generate':
            item = self.server.monitor.generate_summary()
            if not item:
                return self.send({'error':'行情尚未就绪，暂无法生成总结'},503)
            return self.send(item,200)
        if self.path not in ('/api/refresh','/api/rebuild-baseline'):
            return self.send({'error':'路径不存在'},404)
        ok = self.server.monitor.trigger(self.path.endswith('baseline'))
        self.send({'accepted':ok},202 if ok else 429)


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--host',default=os.getenv('MONITOR_HOST','').strip() or '127.0.0.1')
    parser.add_argument('--port',type=int,default=os.getenv('MONITOR_PORT','8765'))
    parser.add_argument('--interval',type=int,default=os.getenv('MONITOR_INTERVAL','15'))
    parser.add_argument('--no-browser',action='store_true',
                        default=os.getenv('MONITOR_NO_BROWSER','').strip().lower() in ('1','true','yes'))
    args = parser.parse_args(argv)
    args.host = args.host.strip()
    if not args.host:
        parser.error('host 不能为空')
    if not 1<=args.port<=65535:
        parser.error('port 必须为 1 至 65535 的整数')
    if not 1<=args.interval<=86400:
        parser.error('interval 必须为 1 至 86400 的整数')
    return args


def main():
    args = parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s')
    db.init()
    with ThreadingHTTPServer((args.host,args.port),Handler) as server:
        server.monitor = m = Monitor(args.interval)
        def shutdown(signum,frame):
            m.stop_event.set()
            fetcher.stop_event.set()
            m.event.set()

        signal.signal(signal.SIGINT,shutdown)
        signal.signal(signal.SIGTERM,shutdown)
        server.timeout = .25
        worker = threading.Thread(target=m.run,daemon=True)
        worker.start()
        url = f'http://{args.host}:{server.server_port}'
        print(url,flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            while not m.stop_event.is_set():
                server.handle_request()
        finally:
            shutdown(None,None)
            server.server_close()
            deadline = time.monotonic()+8
            worker.join(8)
            if m.t1_thread:
                m.t1_thread.join(max(0,deadline-time.monotonic()))


if __name__=='__main__':
    main()
