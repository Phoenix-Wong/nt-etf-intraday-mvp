from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import re
import shutil
import subprocess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from datetime import datetime, timedelta, timezone
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import analyzer as a
import db
import fetcher
import monitor
import server
import summary as sm
from config import POOL, TZ


class FakeClock:
    def __init__(self, current=None, mono=100.0):
        self.current = current or datetime.fromisoformat('2026-01-07T09:30:00').replace(tzinfo=TZ)
        self.mono = mono

    def now(self):
        return self.current

    def monotonic(self):
        return self.mono


class FakeFeed:
    def __init__(self):
        self.history_data = {}
        self.quotes_data = {}
        self.health_data = {}
        self.share_replies = []
        self.share_calls = 0
        self.stopped = False

    def histories(self, codes, short=False):
        return self.history_data

    def realtime(self):
        return self.quotes_data, dict(self.health_data)

    def shares(self, day):
        self.share_calls += 1
        if callable(self.share_replies):
            return self.share_replies(day)
        if self.share_replies:
            nxt = self.share_replies.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return []

    def stop(self):
        self.stopped = True


class AlgorithmTests(unittest.TestCase):
    def setUp(self):
        self.base = {m:a.BaselineSlot(m*10,50,20) for m in a.SLOTS}

    def test_clock_status_and_staleness_alignment(self):
        self.assertEqual(a.phase(stamp('11:30:00')),'continuous')
        self.assertEqual(a.market_status(stamp('11:30:00')),'交易中')
        self.assertEqual(a.phase(stamp('11:30:01')),'break')
        self.assertEqual(a.market_status(stamp('11:30:01')),'午休')
        self.assertEqual(a.market_status(stamp('09:29:59')),'盘前')
        self.assertEqual(a.market_status(stamp('15:00:00')),'已收盘')
        self.assertFalse(a.is_quote_stale(stamp('10:00:00'),stamp('10:01:30'),stamp('10:01:30')))
        self.assertTrue(a.is_quote_stale(stamp('10:00:00'),stamp('10:01:31'),stamp('10:01:31')))
        self.assertTrue(a.is_snapshot_stale(None,stamp('10:00:00')))
        self.assertTrue(a.is_snapshot_stale(stamp('14:59:59'),stamp('15:00:05')))
        self.assertFalse(a.is_snapshot_stale(stamp('15:00:02'),stamp('15:00:05')))
        self.assertEqual(a.open_slot_delta(130,{5:100},self.base,6),(10,30,10.0))

    def test_interpolation(self):
        for hm,mm in [('09:00',1),('09:31',1),('09:36',6),('11:30',120),
                      ('12:30',120),('13:00',120),('13:01',121),('15:00',240),('16:00',240)]:
            with self.subTest(hm=hm):
                self.assertEqual(a.minute(hm),mm)
                self.assertEqual(a.interpolate(self.base,a.minute(hm)),mm*10)
        self.assertIsNone(a.interpolate({},1))

    def test_complete_days_only(self):
        days = {str(i):dict.fromkeys(a.SLOTS,i) for i in range(10,32)}
        days['30'].pop(5)
        days['31'][5] = 1000000
        base = a.baseline(days,'31')
        self.assertEqual(base[10],(39,19.5,20))
        self.assertEqual(a.baseline(days,'32')[10],(41,20.5,20))

    def test_pulse(self):
        self.assertEqual(a.pulse(30,{},self.base,1),3)
        self.assertEqual(a.pulse(100,{5:100},self.base,5),2)
        self.assertEqual(a.pulse(130,{5:100,10:30},self.base,6),3)
        self.assertIsNone(a.pulse(130,{},self.base,6))

    def test_controls(self):
        values = {'588000':2,'159949':4,'512050':1}
        self.assertEqual(a.spread('STAR50',4,values),2)
        self.assertEqual(a.spread('CHINEXT',4,values),1)
        self.assertEqual(a.spread('CSI300',3,values),1.5)
        self.assertIsNone(a.spread('STAR50',3,{'588000':0}))

    def test_signals(self):
        for m,p,gap,score,label in [(1.6,1,1.25,20,'LIKELY_BUY'),(1,2.5,1.3,-20,'LIKELY_SELL'),
            (3,4,1.24,90,'MARKET_WIDE'),(2,1,2,19,'HIGH_CHURN'),(1,1,2,80,'NORMAL'),
            (2,1,None,70,'UNKNOWN')]:
            self.assertEqual(a.classify(m,p,gap,score),label)

    def test_direction(self):
        q = dict(active_buy_pct=75,ob_imbalance_pct=-100,price=2,high=3,low=1,open=2,pct_chg=0)
        self.assertAlmostEqual(a.direction_score(q),10/0.6)
        self.assertEqual(a.direction_score(dict(q,iopv_prem_pct=.5)),50)
        self.assertEqual(a.direction_score({'iopv_prem_pct':-.4}),-100)
        self.assertIsNone(a.direction_score({}))

    def test_core_aggregation(self):
        quotes = {c:dict(cum_amt=50 if i['is_control'] else 100,iopv_prem_pct=.1) for c,i in POOL.items()}
        quotes['510300'].update(cum_amt=300,iopv_prem_pct=.2,active_buy_pct=60)
        quotes['510310']['active_buy_pct'] = 40
        rows,groups = a.analyze(quotes,dict.fromkeys(POOL,self.base),{},5)
        self.assertEqual((len(rows),len(groups)),(15,6))
        self.assertEqual(groups[0]['cum_multiple'],3)
        self.assertAlmostEqual(groups[0]['iopv_prem_pct'],.15)
        buy_score = (40*100 + 25*40)/65
        sell_score = (40*50 - 25*40)/65
        self.assertAlmostEqual(groups[0]['direction_score'],(3*buy_score + sell_score + 2*50)/6)
        self.assertEqual(groups[0]['anomaly_count'],4)
        self.assertEqual(groups[0]['active_buy_pct'],55)
        self.assertEqual(groups[0]['sample_days'],20)
        self.assertEqual(groups[-1]['cum_amt'],100)
        self.assertEqual(rows[-1]['signal_label'],'CONTROL')


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.store = db.MonitorStore(self.data_dir)
        self.store.init()

    def test_wal_roundtrip_and_cooldown(self):
        base = {'510300':{5:(100,100,20)}}
        day = '2026-01-05'
        self.store.save_base(base,day)
        self.assertEqual(self.store.load_base(day),base)
        row = dict(code='510300',price=4,cum_amt=200,iopv_prem_pct=.1,signal_label='LIKELY_BUY',
                   cum_multiple=2,excess_amt_yi=.000001,direction_score=50,summary='测试')
        for hm in ('09:35:00','09:39:59','09:40:00'):
            self.store.record(day,hm,[row],[dict(row,code='CSI300')])
        self.assertEqual(len(self.store.alerts()),4)
        self.assertTrue(all(r['pulse_5m_multiple'] is None for r in self.store.alerts()))
        self.store.record(day,'09:40:10',[dict(row,signal_label='LIKELY_SELL')],[])
        self.assertEqual(len(self.store.alerts()),5)
        with self.store.connect() as con:
            self.assertEqual(con.execute('PRAGMA journal_mode').fetchone()[0],'wal')
        self.assertEqual(len(self.store.premiums(day)),4)

    def test_alert_pulse_migration(self):
        with self.store.connect() as con:
            con.execute('DROP TABLE intraday_alerts')
            con.execute('''CREATE TABLE intraday_alerts(
                id INTEGER PRIMARY KEY,trade_date TEXT,trigger_time TEXT,scope_type TEXT,scope_key TEXT,
                signal_label TEXT,cum_multiple REAL,excess_amt_yi REAL,iopv_prem_pct REAL,
                direction_score REAL,summary TEXT)''')
            con.execute("INSERT INTO intraday_alerts(summary) VALUES('已有记录')")
        self.store.init()
        self.store.init()
        row = dict(code='510300',signal_label='LIKELY_BUY',cum_multiple=2,excess_amt_yi=1,
                   iopv_prem_pct=.1,direction_score=45,summary='新记录',pulse_5m_multiple=3.25)
        self.store.record(DAY,'10:20:15',[row],[dict(row,code='CSI300',pulse_5m_multiple=4.5)])
        by_scope = {r['scope_type']:r for r in self.store.alerts()}
        self.assertEqual(by_scope['index']['pulse_5m_multiple'],4.5)
        self.assertEqual(by_scope['etf']['pulse_5m_multiple'],3.25)
        old = by_scope[None]
        self.assertEqual((old['summary'],old['pulse_5m_multiple']),('已有记录',None))

    def test_legacy_history_migration_and_backup(self):
        mig_dir = self.data_dir/'legacy'
        mig_dir.mkdir()
        raw = {'version':2,'closed':{
            '510300':{
                DAY:{'5':100,'10':float('nan'),'15':-1,'20':None,'25':float('inf'),'30':0,'180':500,'999':1},
                '2026-01-03':{'5':999},  # 周六应过滤
            },
            '999999':{DAY:{'5':888}},
        }}
        legacy = mig_dir/'history.json'
        legacy.write_text(json.dumps(raw),encoding='utf-8')
        store = db.MonitorStore(mig_dir)
        store.init(cutoff=stamp('12:00'))
        self.assertFalse(legacy.exists())
        self.assertTrue((mig_dir/'history.json.migrated').exists())
        self.assertEqual(store.load_closed_bars(cutoff=stamp('12:00')),{'510300':{DAY:{5:100,30:0}}})
        # 精确槽位边界：09:35 槽在 09:35:00 被拒，09:35:01 接纳；支持带时区 ISO 字符串、T 分隔与跨时区 datetime
        self.assertEqual(store.load_closed_bars(cutoff=stamp('09:35:00')),{})
        self.assertEqual(store.load_closed_bars(cutoff=DAY+'T09:35:00'),{})
        self.assertEqual(store.load_closed_bars(cutoff=DAY+'T09:35:00+08:00'),{})
        self.assertEqual(store.load_closed_bars(cutoff=DAY+' 09:35'),{})
        self.assertEqual(store.load_closed_bars(cutoff=stamp('09:35:01')),{'510300':{DAY:{5:100}}})
        self.assertEqual(store.load_closed_bars(cutoff=DAY+'T01:35:01+00:00'),{'510300':{DAY:{5:100}}})
        self.assertEqual(store.load_closed_bars(cutoff=DAY+'T01:35:01Z'),{'510300':{DAY:{5:100}}})
        utc_after = datetime(2026,1,7,1,35,1,tzinfo=timezone.utc)
        self.assertEqual(store.load_closed_bars(cutoff=utc_after),{'510300':{DAY:{5:100}}})
        for bad_cutoff in ('not-a-timestamp','','   '):
            with self.assertRaises(ValueError):
                store.load_closed_bars(cutoff=bad_cutoff)
        # 幂等重入不报错
        store.init(cutoff=stamp('12:00'))
        self.assertEqual(store.load_closed_bars(cutoff=stamp('12:00')),{'510300':{DAY:{5:100,30:0}}})
        # 若表非空且新放入 history.json，不应覆盖且保留文件
        (mig_dir/'history.json').write_text(json.dumps({'version':2,'closed':{'510300':{DAY:{'5':999}}}}),encoding='utf-8')
        store.init(cutoff=stamp('12:00'))
        self.assertTrue((mig_dir/'history.json').exists())
        self.assertEqual(store.load_closed_bars(cutoff=stamp('12:00'))['510300'][DAY][5],100)

        # 超大整数（> int64 最大值）迁移不触发 OverflowError，且已有 .migrated 备份不被覆盖
        big_dir = self.data_dir/'big_int_mig'
        big_dir.mkdir()
        (big_dir/'history.json.migrated').write_text('old-backup',encoding='utf-8')
        (big_dir/'history.json').write_text(json.dumps({'version':2,'closed':{
            '510300':{DAY:{'5':9223372036854775808,'10':200}}
        }}),encoding='utf-8')
        big_store = db.MonitorStore(big_dir)
        big_store.init(cutoff=stamp('12:00'))
        self.assertEqual((big_dir/'history.json.migrated').read_text(encoding='utf-8'),'old-backup')
        self.assertTrue((big_dir/'history.json.migrated.1').exists())
        loaded_big = big_store.load_closed_bars(cutoff=stamp('12:00'))
        self.assertEqual(loaded_big['510300'][DAY][10],200.0)
        self.assertAlmostEqual(loaded_big['510300'][DAY][5],float(9223372036854775808))

        # 损坏或旧版本 history.json 不阻塞启动
        for name,payload in [('bad_json','{not json'),('v1',json.dumps({'version':1,'closed':{}}))]:
            d = self.data_dir/name
            d.mkdir()
            (d/'history.json').write_text(payload,encoding='utf-8')
            s = db.MonitorStore(d)
            with self.assertLogs(level='WARNING'):
                s.init(cutoff=stamp('12:00'))
            self.assertEqual(s.load_closed_bars(),{})
            self.assertTrue((d/'history.json').exists())

    def test_slot_and_read_side_sanitization(self):
        # 写侧拒绝浮点槽、非规范字符串、布尔键/布尔金额
        bad_input = {'510300':{DAY:{5.9:100,5.0:100,'05':100,'+5':100,True:100,10:True,15:False,'5':250}}}
        saved = self.store.save_closed_bars(bad_input,cutoff=stamp('12:00'))
        self.assertEqual(saved,{'510300':{DAY:{5:250}}})
        # 读侧隔离直接注入 DB 的脏行（含非整数 REAL 槽位 10.5、NaN、负值、周末）
        with self.store.connect() as con:
            con.executemany('INSERT OR REPLACE INTO closed_bars_5m VALUES(?,?,?,?)',[
                ('510300',DAY,10.5,300),('510300',DAY,15,float('nan')),('510300',DAY,20,-5),
                ('510300',DAY,25,None),('510300','2026-01-03',5,400),('510300',DAY,999,10),
            ])
        self.assertEqual(self.store.load_closed_bars(cutoff=stamp('12:00')),{'510300':{DAY:{5:250}}})
        self.assertEqual(self.store.load_closed_bars(max_days=0),{})
        self.assertEqual(self.store.load_closed_bars(max_days=-3),{})

    def test_closed_bars_full_retention_and_24_day_window(self):
        # 构造 30 个连续工作日
        days = []
        cur = datetime(2025,11,3)
        while len(days)<30:
            if cur.weekday()<5:
                days.append(cur.strftime('%Y-%m-%d'))
            cur += timedelta(days=1)
        fresh = {'510300':{d:{5:100+i} for i,d in enumerate(days)}}
        saved = self.store.save_closed_bars(fresh)
        self.assertEqual(len(saved['510300']),30)
        # 磁盘全量留存 30 日
        full = self.store.load_closed_bars(max_days=None)
        self.assertEqual(len(full['510300']),30)
        # 默认内存工作集按最近 24 个交易日加载
        recent = self.store.load_closed_bars(max_days=24)
        self.assertEqual(list(recent['510300']),days[-24:])

    def test_nested_data_dir_auto_created(self):
        nested = db.MonitorStore(self.data_dir/'new'/'nested'/'data')
        nested.init()
        nested.save_closed_bars({'510300':{DAY:{5:123}}})
        self.assertTrue(nested.db_path.exists())
        self.assertEqual(nested.load_closed_bars(),{'510300':{DAY:{5:123}}})

    def test_curve_partial_and_future(self):
        base = {m:a.BaselineSlot(m*10,50,20) for m in a.SLOTS}
        rows,_ = a.analyze({'510300':dict(cum_amt=125,iopv_prem_pct=.02)},{'510300':base},{},6)
        snap = dict(trade_date='2026-01-05',quote_time='09:36:00',etfs=rows)
        state = (snap,{'510300':base},{'510300':{5:100,10:20}},6)
        pts = monitor.curve('510300',state,self.store)['points']
        self.assertEqual(pts[2]['bar_amt'],25)
        self.assertEqual(pts[2]['base_cum_amt'],60)
        self.assertEqual(pts[2]['iopv_prem_pct'],.02)
        self.assertIsNone(pts[3]['cum_amt'])
        self.assertEqual(pts[-1]['time'],'15:00')


DAY = '2026-01-07'


def stamp(hm):
    return datetime.fromisoformat(DAY+'T'+hm).replace(tzinfo=TZ)


def quote(hm,amount=100):
    return dict(ts=stamp(hm),price=4,cum_amt=amount,iopv_prem_pct=.2)


def bar(hm,value):
    return f'{DAY} {hm},1,1,1,1,1,{value},0,0'


class FeedTests(unittest.TestCase):
    def test_unclosed_bar_cannot_create_next_pulse(self):
        lines = [bar('09:35',10)]
        bars = fetcher.parse_bars(lines,stamp('09:34:59')).get(DAY,{})
        self.assertEqual(bars,{})
        base = {10:a.BaselineSlot(100,50,20)}
        self.assertIsNone(a.pulse(130,bars,base,6))
        closed = fetcher.parse_bars([bar('09:35',100)],stamp('09:35:02'))
        self.assertEqual(a.pulse(130,closed[DAY],base,6),3)

    def test_history_bad_rows_are_isolated(self):
        lines = [None,'bad',bar('09:30',4),bar('12:00',5),bar('15:01',6),bar('09:36',7),
                 bar('09:35',0),bar('09:40','NaN'),bar('09:45','inf'),bar('09:50',-1),
                 bar('10:00',8).replace(DAY,'2026-02-31'),bar('10:05',9)]
        self.assertEqual(fetcher.parse_bars(lines,stamp('15:30')), {DAY:{5:0,35:9}})
        for bad in (None,-1,float('inf'),float('nan')):
            days = {DAY:dict.fromkeys(a.SLOTS,1)}
            days[DAY][10] = bad
            self.assertEqual(a.baseline(days,'2026-01-08'),{})

    def test_merge_preserves_amount_clock_and_window(self):
        for early,late,merge in [('09:34:59','09:35:01',False),('09:35:00','09:35:01',False),
                                 ('09:36:00','09:36:16',False),('09:36:00','09:36:15',True)]:
            em = dict(quote(early),iopv=4)
            qq = dict(quote(late),active_buy_pct=51)
            rows,health = fetcher.merge_quotes({'510300':em},{'510300':qq})
            self.assertEqual(bool(rows['510300'].get('iopv')),merge)
            self.assertEqual(health['eastmoney'],int(merge))
            self.assertEqual(rows['510300']['ts'],stamp(early if merge else late))
            em['cum_amt'] = None
            self.assertEqual(fetcher.merge_quotes({'510300':em},{'510300':qq})[0]['510300']['ts'],stamp(late))

    def test_east_bad_rows_and_string_epoch(self):
        row = dict(f12='510300',f124=str(int(stamp('10:00').timestamp())),f2=4,f6=100,f441=4.01)
        result = fetcher.parse_east_quotes([None,{},dict(row,f124='1e90'),
                                            dict(row,f12='999999'),dict(row,f12=[]),row])
        self.assertEqual(list(result),['510300'])
        self.assertEqual(result['510300']['ts'],stamp('10:00'))
        self.assertEqual(result['510300']['iopv'],4.01)

    def test_shares_require_adjacent_pair(self):
        def payload(day,v,w):
            return json.dumps({'result':[None,dict(STAT_DATE=day,SEC_CODE='510300',TOT_VOL=v),
                                        dict(STAT_DATE=day,SEC_CODE='510310',TOT_VOL=w)]})
        replies = [payload('2026-01-06','bad',15),payload('2026-01-05',10,12),
                   payload('2026-01-02',8,11)]
        calls = []
        def fake_get(url,referer,encoding):
            calls.append(url)
            return replies[len(calls)-1]
        feed = fetcher.LiveMarketFeed(http_get=fake_get)
        data = feed.shares(stamp('10:00').date())
        self.assertEqual(len(calls),2)
        self.assertEqual(data,[dict(code='510310',trade_date='2026-01-06',previous_date='2026-01-05',
                                    shares=150000,delta_shares=30000)])
        seq = [replies[0],TimeoutError(),replies[2]]
        def flaky_get(url,referer,encoding):
            nxt = seq.pop(0)
            if isinstance(nxt,Exception):
                raise nxt
            return nxt
        self.assertEqual(fetcher.LiveMarketFeed(http_get=flaky_get).shares(stamp('10:00').date()),[])

    def test_shutdown_interrupts_retries(self):
        class ImmediateStop:
            def is_set(self):
                return False
            def wait(self,timeout):
                return True
        attempts = []
        def fail_get(url,referer,encoding):
            attempts.append(url)
            raise OSError('network down')
        feed = fetcher.LiveMarketFeed(http_get=fail_get,stop_event=ImmediateStop())
        with self.assertRaises(InterruptedError):
            feed.east('test')
        self.assertEqual(len(attempts),1)

    def test_ui_uses_config_and_escapes_text(self):
        page = (ROOT/'static/index.html').read_text()
        self.assertIn('r.cum_multiple>=s.thresholds.cum',page)
        self.assertIn('<script src="/static/notifications.js"></script>',page)
        for text in ('r.name','r.summary','r.scope_key','r.code','r.signal_label','p.time'):
            self.assertIn('esc('+text+')',page)
        for text in ('当日累计成交额（亿）','20 日同时点中位数（亿）','高于中位数（超额）',
                     '下方面板：IOPV 折溢价率','成交额（亿元）','红柱=溢价'):
            self.assertIn(text,page)

    def test_popup_contract(self):
        page = (ROOT/'static/index.html').read_text()
        js = (ROOT/'static/notifications.js').read_text()
        for token in ('id="popups"','id="popupToggle"','id="popupTest"','模拟演练','查看分时',
                      'MonitorNotifications.createNotificationController','scrollIntoView','Escape'):
            self.assertIn(token,page)
        for token in ('seenAlertId','seenPulses','Number.isFinite(r.pulse_5m_multiple)',
                      'expireAlertBatch','markSummaryRead'):
            self.assertIn(token,js)
        card = page.split('card.innerHTML=`',1)[1].split('`',1)[0]
        for expr in ('r.name','r.code',"(r.trade_date||'').slice(5)",'r.trigger_time','r.summary','mult(r.pulse_5m_multiple)',
                     'mult(r.cum_multiple)',"fmt(r.excess_amt_yi,2,'',true)",
                     "fmt(r.iopv_prem_pct,3,'%',true)","fmt(r.direction_score,1,'',true)"):
            self.assertIn('esc('+expr+')',card)
        self.assertIn('esc(labels[r.signal_label])',page)
        for expr in re.findall(r'\$\{([^}]+)\}',card):
            if expr.startswith(('demo?', 'pulse?')):
                self.assertRegex(expr,"^[a-z]+\\?'[^']*':'[^']*'$")
            elif expr!='badge(r)':
                self.assertRegex(expr,r'^esc\(.*\)$')


@unittest.skipUnless(shutil.which('node'),'浏览器提醒状态机测试需要本机 Node.js')
class PopupTests(unittest.TestCase):
    def run_node(self,scenario):
        module_path = json.dumps(str(ROOT/'static/notifications.js'))
        preamble = f"""
        const assert=require('node:assert/strict')
        const {{createNotificationController,pulseSlot}}=require({module_path})
        const day='2026-01-07',time='09:35:01'
        const row={{code:'510300',name:'ETF',eligible:true,quote_time:time,signal_label:'MARKET_WIDE',
                   pulse_5m_multiple:3.75,summary:'当前脉冲'}}
        const alert=(id,extra={{}})=>({{id,trade_date:day,trigger_time:time,scope_type:'etf',scope_key:row.code,
                    signal_label:'LIKELY_BUY',summary:'方向预警',pulse_5m_multiple:1.25,...extra}})
        const snapshot=(extra={{}})=>({{trade_date:day,updated_at:day+' '+time,interval:15,
                    thresholds:{{pulse:2.5}},indices:[],etfs:[row],alerts:[],data_sources_health:{{}},...extra}})
        const ctrl=createNotificationController({{enabled:true,maxItems:4,autoCloseMs:60000}});
        const feed=extra=>ctrl.ingestSnapshot(snapshot(extra));
        """
        code = preamble + '\n;(async()=>{\n' + scenario + "\nconsole.log('__NODE_TEST_DONE__');\n})().catch(e=>{console.error(e);process.exitCode=1});\n"
        result = subprocess.run(['node'],input=code,text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('__NODE_TEST_DONE__',result.stdout)

    def test_baseline_and_exact_merge(self):
        self.run_node("""
        feed({stale:true,alerts:[alert(4)]})
        feed({updated_at:null})
        assert.equal(ctrl.getState().seenAlertId,null)
        feed({alerts:[alert(5)],etfs:[{...row,quote_time:'09:35:00'}]})
        feed({alerts:[alert(5)],etfs:[{...row,quote_time:'09:35:00'}]})
        assert.equal(ctrl.getItems().length,0)
        const eff=feed({alerts:[alert(6),alert(5)]})
        assert.equal(eff.resetAlertTimer,true)
        feed({alerts:[alert(6)]})
        const items=ctrl.getItems()
        assert.equal(items.length,1)
        assert.equal(items[0].pulse,true)
        assert.equal(items[0].data.trigger_time,'09:35:01')
        assert.equal(items[0].data.pulse_5m_multiple,3.75)
        assert.equal(items[0].data.signal_label,'LIKELY_BUY')
        assert.equal(items[0].data.summary,'方向预警')
        """)

    def test_separate_times_and_new_day(self):
        self.run_node("""
        feed({etfs:[]})
        feed({alerts:[alert(1,{trigger_time:'09:35:00'})]})
        const items=ctrl.getItems()
        assert.equal(items.length,2)
        assert.equal(items[0].data.trigger_time,'09:35:01')
        assert.equal(items[0].pulse,true)
        assert.equal(items[0].data.summary,'当前脉冲')
        assert.equal(items[1].data.trigger_time,'09:35:00')
        assert.equal(items[1].pulse,false)
        assert.equal(items[1].data.pulse_5m_multiple,1.25)
        feed({trade_date:'2026-01-08',alerts:[alert(2)]})
        const nextDay=ctrl.getItems()
        assert.equal(nextDay.length,1)
        assert.equal(nextDay[0].data.trade_date,'2026-01-08')
        assert.equal(nextDay[0].data.summary,'当前脉冲')
        """)

    def test_invalid_rows_and_legacy_dates(self):
        self.run_node("""
        const quiet={...row,pulse_5m_multiple:1}
        feed({etfs:[]})
        let id=0
        for(const etfs of [[],[{...row,stale:true}],[{...row,is_control:true}],[{...row,eligible:false}]]){
          feed({etfs,alerts:[alert(++id)]})
          assert.equal(ctrl.getState().seenAlertId,id)
          feed({etfs:[quiet],alerts:[alert(id)]})
        }
        feed({etfs:[quiet],alerts:[alert(++id,{trade_date:null}),alert(++id,{scope_type:'index'})]})
        assert.equal(ctrl.getState().seenAlertId,id)
        assert.equal(ctrl.getItems().length,0)
        feed({etfs:[quiet],alerts:[alert(++id)]})
        assert.equal(ctrl.getItems().length,1)
        """)

    def test_reenable_resync_and_id_rollback(self):
        self.run_node("""
        feed({etfs:[],alerts:[alert(1)]})
        const off=ctrl.setEnabled(false)
        assert.equal(off.cancelAlertTimer,true)
        const on=ctrl.setEnabled(true)
        assert.equal(on.needsPoll,true)
        // 重开后遇到 stale 快照不消耗重同步标记
        feed({stale:true,alerts:[alert(2)]})
        // 真正有效快照仅静默同步基线不补发
        feed({etfs:[],alerts:[alert(5)]})
        assert.equal(ctrl.getState().seenAlertId,5)
        assert.equal(ctrl.getItems().length,0)
        feed({etfs:[],alerts:[alert(6)]})
        assert.equal(ctrl.getItems().length,0)
        // 数据库重建导致 ID 从 80 回退到 2 -> 自动重建基线
        feed({etfs:[],alerts:[alert(80)]})
        feed({etfs:[],alerts:[]})
        assert.equal(ctrl.getState().seenAlertId,80)
        feed({alerts:[alert(2),alert(1)]})
        assert.equal(ctrl.getState().seenAlertId,2)
        assert.equal(ctrl.getItems().length,0)
        feed({alerts:[alert(3)]})
        assert.equal(ctrl.getItems().length,1)
        assert.equal(ctrl.getItems()[0].pulse,false)
        """)

    def test_summary_notice_and_batch_auto_close(self):
        self.run_node("""
        const meta=(extra={})=>({trade_date:day,generated_at:day+' 15:01:00',is_final:true,
          completeness:'complete',headline:'今日复盘完成',t1_verified_at:null,...extra})
        assert.equal(pulseSlot('09:35:00'),1)
        assert.equal(pulseSlot('09:35:01'),2)
        // 首屏尚无终版 -> 首次生成当日终版弹轻提醒且不启动 60s 告警定时
        feed({etfs:[],alerts:[],latest_summary:null})
        const first=feed({etfs:[],alerts:[],latest_summary:meta()})
        assert.equal(first.summaryDotVisible,true)
        assert.equal(first.resetAlertTimer,false)
        assert.equal(ctrl.getItems().length,1)
        assert.equal(ctrl.getItems()[0].kind,'summary')
        // 同日 15:05 升级 48 柱绝不重复弹第二条轻提醒
        feed({etfs:[],alerts:[],latest_summary:meta({generated_at:day+' 15:05:00'})})
        assert.equal(ctrl.getItems().length,1)
        // 标记已读后红点隐藏，再收到同版本不重亮
        assert.equal(ctrl.markSummaryRead(meta({generated_at:day+' 15:05:00'})).summaryDotVisible,false)
        const afterRead=feed({etfs:[],alerts:[],latest_summary:meta({generated_at:day+' 15:05:00'})})
        assert.equal(afterRead.summaryDotVisible,null)

        // 同时推入 3 条异常脉冲演练弹窗：与总结提醒共存，上限 4 条
        const sample={name:'示例ETF',code:'510300',targetValue:'510300',trade_date:day,trigger_time:time,
          signal_label:'LIKELY_BUY',pulse_5m_multiple:3.28,cum_multiple:1.85,excess_amt_yi:2.36,
          iopv_prem_pct:.052,direction_score:32.6,summary:'演练'}
        for(let i=0;i<3;i++){
          const r=ctrl.pushDemoAlert(sample)
          assert.equal(r.resetAlertTimer,true)
        }
        assert.equal(ctrl.getItems().length,4)
        assert.equal(ctrl.getState().alertCount,3)
        // 60 秒到点整批关闭全部异常脉冲弹窗，但保留收盘总结提醒
        const expired=ctrl.expireAlertBatch()
        assert.equal(expired.changed,true)
        assert.equal(expired.cancelAlertTimer,true)
        assert.equal(ctrl.getItems().length,1)
        assert.equal(ctrl.getItems()[0].kind,'summary')
        // 再推 2 条并手动关闭全部脉冲弹窗 -> 取消定时器
        const p1=ctrl.pushDemoAlert(sample)
        const p2=ctrl.pushDemoAlert(sample)
        assert.equal(ctrl.dismiss(p1.item.id).cancelAlertTimer,false)
        assert.equal(ctrl.dismiss(p2.item.id).cancelAlertTimer,true)
        assert.equal(ctrl.clearAll().cancelAlertTimer,true)
        assert.equal(ctrl.getItems().length,0)
        // 跨日首份快照为 stale 时也应立即清除昨日未读红点
        const freshCtrl=createNotificationController({enabled:true,maxItems:4,autoCloseMs:60000});
        const yMeta={trade_date:'2026-01-07',generated_at:'2026-01-07 15:01:00',is_final:true,completeness:'complete',headline:'昨日终版',t1_verified_at:null};
        const r1=freshCtrl.ingestSnapshot(snapshot({trade_date:'2026-01-07',etfs:[],alerts:[],latest_summary:yMeta}));
        assert.equal(r1.summaryDotVisible,true);
        const r2=freshCtrl.ingestSnapshot(snapshot({trade_date:'2026-01-08',stale:true,etfs:[],alerts:[],latest_summary:yMeta}));
        assert.equal(r2.summaryDotVisible,false);
        // P2-06：盘中正常 -> 断流(stale=true)期间历史补齐并首次生成当日终版 -> 仍应点亮红点并弹出总结提醒
        const outageCtrl=createNotificationController({enabled:true,maxItems:4,autoCloseMs:60000});
        outageCtrl.ingestSnapshot(snapshot({trade_date:'2026-01-08',stale:false,etfs:[],alerts:[],latest_summary:null}));
        const todayMeta={trade_date:'2026-01-08',generated_at:'2026-01-08 15:02:00',is_final:true,completeness:'partial_bars',headline:'断流补算终版',t1_verified_at:null};
        const r3=outageCtrl.ingestSnapshot(snapshot({trade_date:'2026-01-08',stale:true,etfs:[],alerts:[],latest_summary:todayMeta}));
        assert.equal(r3.summaryDotVisible,true);
        assert.equal(r3.changed,true);
        assert.equal(outageCtrl.getItems().length,1);
        assert.equal(outageCtrl.getItems()[0].kind,'summary');
        """)

    def test_page_wiring_timers_xss_and_poll_order(self):
        page = (ROOT/'static/index.html').read_text()
        script = page.split('<script>\n',1)[1].split('setInterval(',1)[0]
        module_path = json.dumps(str(ROOT/'static/notifications.js'))
        harness = f"""
        const assert=require('node:assert/strict');
        globalThis.MonitorNotifications=require({module_path});
        const elements={{}};
        const timers=new Map(); let timerId=0;
        const setTimeout=(fn,ms)=>{{const id=++timerId;timers.set(id,{{fn,ms}});return id;}};
        const clearTimeout=id=>{{timers.delete(id);}};
        function fireTimers(){{for(const [id,t] of [...timers]){{timers.delete(id);t.fn();}}}}
        const cardNodes=[];
        const document={{
          getElementById(id){{return elements[id]??={{options:[],hidden:false,setAttribute(){{}}}};}},
          createElement(){{
            const node={{innerHTML:'',_q:{{}},
              remove(){{const i=cardNodes.indexOf(node);if(i>=0)cardNodes.splice(i,1);}},
              querySelector(sel){{return node._q[sel]??={{}};}}}};
            return node;
          }},
          querySelector(){{return {{getContext(){{}}}};}} ,querySelectorAll(){{return [];}},addEventListener(){{}}
        }};
        class ResizeObserver{{observe(){{}}}}
        elements.popupList={{
          prepend(node){{cardNodes.unshift(node);}},
          replaceChildren(...nodes){{cardNodes.splice(0,cardNodes.length,...nodes);}},
          get childElementCount(){{return cardNodes.length;}}
        }};
        """
        scenario = """
        loadCurve=async()=>{};
        const day='2026-01-07',time='09:35:01';
        const row={code:'510300',name:'ETF',eligible:true,quote_time:time,signal_label:'MARKET_WIDE',
                   pulse_5m_multiple:3.75,summary:'当前脉冲'};
        const alert=(id,extra={})=>({id,trade_date:day,trigger_time:time,scope_type:'etf',scope_key:row.code,
                    signal_label:'LIKELY_BUY',summary:'方向预警',pulse_5m_multiple:1.25,...extra});
        const snapshot=(extra={})=>({trade_date:day,updated_at:day+' '+time,interval:15,
                    thresholds:{pulse:2.5},indices:[],etfs:[row],alerts:[],data_sources_health:{},...extra});
        // 1. poll(true) 新旧响应乱序保护
        syncNotifications(notifications.ingestSnapshot(snapshot({etfs:[],alerts:[alert(1)]})));
        const toggle=$('popupToggle').onclick;
        toggle();
        const waiting=[];
        api=()=>new Promise(resolve=>waiting.push(resolve));
        const oldReq=poll();
        const freshReq=toggle();
        assert.equal(waiting.length,2);
        waiting[0](snapshot({alerts:[alert(2)]}));
        await oldReq;
        assert.equal(notifications.getState().seenAlertId,1);
        waiting[1](snapshot({alerts:[alert(3)]}));
        await freshReq;
        assert.equal(notifications.getState().seenAlertId,3);
        assert.equal(cardNodes.length,0);
        // 2. 真实 60000ms 整批定时器 + 差量 DOM 节点身份保留
        $('popupTest').onclick();
        const firstNode=cardNodes[0];
        $('popupTest').onclick();
        assert.equal(cardNodes.length,2);
        assert.equal(cardNodes[1],firstNode);
        assert.equal(timers.size,1);
        assert.equal([...timers.values()][0].ms,60000);
        fireTimers();
        assert.equal(cardNodes.length,0);
        assert.equal(timers.size,0);
        // 3. 收盘轻提醒与 renderSummary 正文 XSS 转义
        const meta={trade_date:day,generated_at:day+' 15:01:00',is_final:true,completeness:'complete',
                    headline:'初版<img src=x>',t1_verified_at:null};
        syncNotifications(notifications.ingestSnapshot(snapshot({etfs:[],alerts:[],latest_summary:null})));
        syncNotifications(notifications.ingestSnapshot(snapshot({etfs:[],alerts:[],latest_summary:meta})));
        assert.equal(cardNodes.length,1);
        assert.ok(cardNodes[0].innerHTML.includes('&lt;img src=x&gt;'));
        assert.ok(!cardNodes[0].innerHTML.includes('<img'));
        assert.equal(timers.size,0);
        renderSummary({
          trade_date:day,generated_at:day+' 15:01:00',quote_time:'15:00:00',is_final:true,
          completeness:{status:'complete',label:'完整<b>标签</b>',bars_full_count:12,core_total:12,snapshot_count:20,baseline_days:20},
          headline:'<script>alert(1)</script>放量',
          overview:{core_amt_yi:100,core_base_amt_yi:60,core_multiple:1.67,core_excess_amt_yi:40,control_median_multiple:1.1,overall_spread:1.52,overall_direction_score:35,alert_count:2,buy_alert_count:2,sell_alert_count:0,churn_alert_count:0},
          sessions:[{key:'open_1h',label:'早盘',range:'09:30-10:30',status:'complete',amt_yi:20,base_amt_yi:10,excess_amt_yi:10,multiple:2}],
          indices:[{code:'CSI300',name:'沪深300',cum_amt_yi:40,cum_multiple:1.8,excess_amt_yi:18,control_spread:1.5,max_pulse_5m:3.2,max_pulse_time:'14:35',direction_score:40,iopv_prem_pct:0.05,signal_label:'LIKELY_BUY'}],
          rankings:{top_excess:[],top_pulse:[]},controls:[],highlights:[],
          t1_verification:{status:'pending',verdict:'pending',verdict_label:'待复核',verdict_text:'待更新',items:[]}
        });
        assert.ok($('summaryBody').innerHTML.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
        assert.ok(!$('summaryBody').innerHTML.includes('<script>'));
        assert.equal($('summaryDot').hidden,true);
        // 4. 盘中看历史日期后刷新复盘自动切回 __live__
        $('summaryDate').value='2026-01-06';
        api=async(path)=>path==='summaries'?{items:[{trade_date:'2026-01-06',is_final:true}]}:{
          trade_date:day,generated_at:day+' 10:15:00',quote_time:'10:15:00',is_final:false,
          completeness:{status:'intraday_preview',label:'盘中预览'},headline:'预览',
          overview:{},sessions:[],indices:[],rankings:{top_excess:[],top_pulse:[]},controls:[],highlights:[],
          t1_verification:{status:'pending',verdict:'pending',verdict_label:'待复核',verdict_text:'',items:[]}
        };
        await $('summaryGen').onclick();
        assert.equal($('summaryDate').value,'__live__');
        console.log('__NODE_PAGE_DONE__');
        """
        code = harness + '\n' + script + '\n;(async()=>{\n' + scenario + '\n})().catch(e=>{console.error(e);process.exitCode=1});\n'
        result = subprocess.run(['node'],input=code,text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('__NODE_PAGE_DONE__',result.stdout)


class DockerTests(unittest.TestCase):
    def test_healthcheck_port(self):
        line = next(line for line in (ROOT/'Dockerfile').read_text().splitlines()
                    if line.startswith('HEALTHCHECK '))
        command = json.loads(line.split(' CMD ',1)[1])
        self.assertEqual(command[:2],['python3','-c'])
        self.assertRegex(command[2],r"""os\.environ\.get\(['"]MONITOR_PORT['"],\s*['"]8765['"]\)""")
        self.assertIn('http://127.0.0.1:{port}/healthz',command[2])

    def test_runtime_files_excluded(self):
        patterns = set((ROOT/'.dockerignore').read_text().splitlines())
        self.assertTrue({'data/','**/monitor.db*','**/history.json','**/history.json.migrated','**/history.tmp'} <= patterns)


class ServerTests(unittest.TestCase):
    @patch('sys.stderr')
    def test_blank_host_and_data_dir(self,stderr):
        for blank in ('','  \t'):
            with self.subTest(blank=blank), patch.dict(os.environ,{'MONITOR_HOST':blank,'MONITOR_DATA_DIR':blank},clear=True):
                args = server.parse_args([])
                self.assertEqual(args.host,'127.0.0.1')
                self.assertEqual(args.data_dir,ROOT/'data')
                self.assertEqual(server.parse_args(['--host','0.0.0.0']).host,'0.0.0.0')
                with self.assertRaises(SystemExit):
                    server.parse_args(['--host',blank])
                self.assertIn('host 不能为空',stderr.write.call_args.args[0])
                with self.assertRaises(SystemExit):
                    server.parse_args(['--data-dir',blank])
                self.assertIn('data-dir 不能为空',stderr.write.call_args.args[0])
        with TemporaryDirectory(dir=ROOT) as tmp:
            file_path = Path(tmp)/'not_a_dir'
            file_path.write_text('x')
            with self.assertRaises(SystemExit):
                server.parse_args(['--data-dir',str(file_path)])
            self.assertIn('data-dir 必须是目录路径',stderr.write.call_args.args[0])

    def test_numeric_limits(self):
        with patch.dict(os.environ,{'MONITOR_PORT':'65535','MONITOR_INTERVAL':'86400'},clear=True):
            args = server.parse_args([])
            self.assertEqual((args.port,args.interval),(65535,86400))
            args = server.parse_args(['--port','1','--interval','1'])
            self.assertEqual((args.port,args.interval),(1,1))

    def test_healthz_and_static_module_without_monitor(self):
        with server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler) as http:
            http.timeout = 0.2
            done = threading.Event()
            def serve():
                while not done.is_set():
                    http.handle_request()
            worker = threading.Thread(target=serve,daemon=True)
            worker.start()
            base_url = f'http://127.0.0.1:{http.server_port}'
            try:
                with urlopen(base_url+'/healthz',timeout=3) as res:
                    self.assertEqual(res.status,200)
                    self.assertEqual(res.headers.get_content_type(),'application/json')
                    self.assertEqual(json.load(res),{'status':'ok'})
                with urlopen(base_url+'/static/notifications.js',timeout=3) as res:
                    self.assertEqual(res.status,200)
                    self.assertEqual(res.headers.get_content_type(),'text/javascript')
                    self.assertIn('createNotificationController',res.read().decode('utf-8'))
            finally:
                done.set()
                worker.join(3)

    def test_env_defaults_and_cli_priority(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(vars(server.parse_args([])),dict(host='127.0.0.1',port=8765,
                                                              interval=15,data_dir=ROOT/'data',no_browser=False))
            os.environ.update(MONITOR_HOST='0.0.0.0',MONITOR_PORT='18765',MONITOR_INTERVAL='30',
                              MONITOR_DATA_DIR='/tmp/custom-etf-data')
            for value in ('1','TRUE','YeS'):
                os.environ['MONITOR_NO_BROWSER'] = value
                self.assertEqual(vars(server.parse_args([])),dict(host='0.0.0.0',port=18765,
                                                                  interval=30,data_dir=Path('/tmp/custom-etf-data'),no_browser=True))
            os.environ.update(MONITOR_NO_BROWSER='false',MONITOR_PORT='invalid',MONITOR_INTERVAL='invalid')
            args = server.parse_args(['--host','localhost','--port','9999','--interval','8',
                                      '--data-dir','/tmp/cli-data','--no-browser'])
            self.assertEqual(vars(args),dict(host='localhost',port=9999,interval=8,
                                             data_dir=Path('/tmp/cli-data'),no_browser=True))

    @patch('sys.stderr')
    def test_invalid_numeric_options(self,stderr):
        for name,overflow in [('port','65536'),('interval','86401')]:
            for value in ('0','-2','1.5','bad',overflow,'9'*40):
                with self.subTest(name=name,value=value), patch.dict(os.environ,{},clear=True):
                    with self.assertRaises(SystemExit):
                        server.parse_args(['--'+name,value])
                    os.environ['MONITOR_'+name.upper()] = value
                    with self.assertRaises(SystemExit):
                        server.parse_args([])


class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.store = db.MonitorStore(tmp.name)
        self.store.init()
        self.base = {m:a.BaselineSlot(m*10,50,20) for m in a.SLOTS}
        self.store.save_base(dict.fromkeys(POOL,self.base),DAY)
        self.clock = FakeClock(stamp('09:30:00'),mono=100.0)
        self.feed = FakeFeed()
        self.m = monitor.Monitor(15,self.store,feed=self.feed,clock=self.clock)

    def update(self,hm,quotes,history=None):
        self.clock.current = stamp(hm)
        self.feed.history_data = history or {}
        self.feed.quotes_data = quotes
        with patch.object(self.m,'schedule_shares'):
            self.m.update(False)
        json.dumps(self.m.state.snapshot,allow_nan=False)
        return self.m.state.snapshot

    def test_own_clocks_staleness_and_snapshot_storage(self):
        quotes = {c:quote('09:36:00',60 if i['is_control'] else 120) for c,i in POOL.items()}
        quotes['510310'] = quote('09:35:00')
        quotes['510330'] = quote('09:34:29',5000)
        s = self.update('09:36:00',quotes,{'510300':{DAY:{5:100}}})
        r1,r2,r3 = s['etfs'][:3]
        self.assertEqual((r1['base_cum_amt'],r2['base_cum_amt']),(60,50))
        self.assertEqual((r1['pulse_5m_multiple'],r2['pulse_5m_multiple']),(2,2))
        self.assertTrue(r3['stale'])
        self.assertIsNone(r3['direction_score'])
        self.assertEqual(s['indices'][0]['anomaly_count'],3)
        self.assertEqual(s['indices'][0]['signal_label'],'UNKNOWN')
        self.assertFalse(any(r['scope_key'] in ('510330','CSI300') for r in s['alerts']))
        times = {r['code']:r['ts_hm'] for r in self.store.premiums(DAY)}
        self.assertEqual(times['510310'],'09:35:00')
        self.assertNotIn('510330',times)
        self.assertEqual(next(r for r in s['alerts'] if r['scope_key']=='510310')['trigger_time'],'09:35:00')
        self.assertEqual(next(r for r in s['alerts'] if r['scope_key']=='510310')['pulse_5m_multiple'],2)
        point = self.m.curve_payload('510310')['points'][1]
        self.assertEqual(point['time'],'09:35:00')

    def test_auction_lunch_and_unconfirmed_close(self):
        for local,hm in [('09:29:30','09:29:30'),('12:01:00','11:30:00'),
                         ('12:10:00','12:10:00'),('15:02:00','14:59:59')]:
            quotes = {c:quote(hm,100 if i['is_control'] else 10000) for c,i in POOL.items()}
            s = self.update(local,quotes)
            self.assertEqual(s['quote_time'],hm)
            self.assertEqual(s['etfs'][0]['signal_label'],'UNKNOWN')
            self.assertFalse(self.store.alerts())
            with self.store.connect() as con:
                self.assertEqual(con.execute('SELECT count(*) FROM intraday_snapshots').fetchone()[0],0)
        s = self.update('15:02:00',{'510300':quote('15:00:04')})
        self.assertEqual(self.store.premiums(DAY)[0]['ts_hm'],'15:00:04')

    def test_closed_bars_and_db_invalid_values(self):
        self.store.save_closed_bars({'510300':{DAY:{'5':100,'10':float('nan'),'15':-1,'20':None,
                                                    '25':float('inf'),'30':0,'999':1}}},cutoff=stamp('12:00'))
        self.assertEqual(self.store.load_closed_bars(cutoff=stamp('12:00')),{'510300':{DAY:{5:100,30:0}}})
        with self.store.connect() as con:
            for k,bad in zip([5,10,15,20],[float('nan'),-1,None,float('inf')]):
                con.execute('UPDATE baseline_5m SET median_bar_amt=? WHERE slot_mm=?',(bad,k))
        self.assertEqual(len(self.store.load_base(DAY)['510300']),44)
        s = self.update('10:00',{'510300':quote('10:00')})
        self.assertIsNone(s['etfs'][0]['base_cum_amt'])
        json.dumps(self.m.curve_payload('510300'),allow_nan=False)

    def test_crossing_during_history_fetch_and_immutable_state(self):
        self.update('09:34:59',{'510300':quote('09:34:59')},{'510300':{DAY:{5:10}}})
        s = self.update('09:36:00',{'510300':quote('09:36:00',130)})
        self.assertIsNone(s['etfs'][0]['pulse_5m_multiple'])
        self.update('09:36:01',{'510300':quote('09:36:01')},{'510300':{DAY:{5:100}}})
        old = self.m.state
        self.m.history['510300'][DAY].update({5:101,10:45})
        self.assertEqual(old.bars['510300'],{5:100})

    def test_outage_without_first_symbol_and_historical_fallback(self):
        s = self.update('09:37:00',{}, {'510310':{DAY:{5:90,10:1000}}})
        self.assertEqual(s['quote_time'],'09:35:00')
        self.assertEqual(s['etfs'][1]['cum_amt'],90)
        self.update('09:37:01',{'510310':quote('09:37:01')})
        s = self.update('09:37:02',{})
        self.assertTrue(s['stale'])
        self.assertEqual(s['quote_time'],'09:37:01')
        self.assertEqual(s['etfs'][1]['price'],4)

    def test_t1_retry_and_restart(self):
        day = stamp('10:00').date()
        items = [dict(code='510300',trade_date='2026-01-06',previous_date='2026-01-05',
                      shares=10000,delta_shares=200)]
        self.feed.share_replies = [[],items]
        self.clock.mono = 100
        self.m.schedule_shares(day,{})
        self.m.t1_thread.join()
        self.assertEqual(self.m.t1_status,'failed_retry')
        self.m.schedule_shares(day,{})
        self.assertEqual(self.feed.share_calls,1)
        self.clock.mono = 401
        self.m.schedule_shares(day,{})
        self.m.t1_thread.join()
        self.assertEqual(self.m.t1_status,'ok')
        restored = monitor.Monitor(15,self.store,feed=FakeFeed(),clock=self.clock)
        self.assertEqual(restored.t1['previous_date'],'2026-01-05')
        self.assertEqual(restored.t1['delta_shares'],200)

    def test_rebuild_independent_cooldown_and_mutex(self):
        self.clock.mono = 10
        self.assertTrue(self.m.trigger(True))
        self.assertFalse(self.m.trigger(True))
        self.assertTrue(self.m.trigger(False))
        self.m.force = False
        self.assertFalse(self.m.trigger(True))
        self.clock.mono = 26
        self.m.rebuilding = True
        self.assertFalse(self.m.trigger(True))
        self.m.rebuilding = False
        self.assertTrue(self.m.trigger(True))
        self.m.stop()
        self.assertTrue(self.feed.stopped)


class SummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.store = db.MonitorStore(tmp.name)
        self.store.init()
        self.base = {m:a.BaselineSlot(m*1e7,5e7,20) for m in a.SLOTS}
        self.bases = dict.fromkeys(POOL,self.base)

    def test_sessions_pulses_t1_and_markdown(self):
        bars = {}
        for code,info in POOL.items():
            bars[code] = {slot:(5e7 if info['is_control'] else 8e7) for slot in a.SLOTS}
        # 在尾盘 14:35（slot=215）制造 510300 脉冲峰值 5x
        bars['510300'][215] = 2.5e8
        quotes = {}
        for code,info in POOL.items():
            total_amt = sum(bars[code].values())
            quotes[code] = dict(cum_amt=total_amt,minute=240,quote_time='15:00:00',
                                price=4.0,pct_chg=0.5,iopv_prem_pct=0.08,
                                active_buy_pct=65.0,ob_imbalance_pct=30.0,
                                eligible=True,official=True,stale=False)
        rows,groups = a.analyze(quotes,self.bases,bars,240)
        alerts = [dict(id=1,trade_date=DAY,trigger_time='14:35:00',scope_type='index',
                       scope_key='CSI300',signal_label='LIKELY_BUY',cum_multiple=1.7,
                       excess_amt_yi=12.0,pulse_5m_multiple=2.9,summary='沪深300 尾盘放量')]
        item = sm.build_summary(DAY,rows,groups,self.bases,bars,[],alerts,
                                is_final=True,generated_at=DAY+' 15:01:00',quote_time='15:00:00')
        json.dumps(item,allow_nan=False)
        self.assertTrue(item['is_final'])
        self.assertEqual(item['completeness']['status'],'partial_bars')
        self.assertEqual(item['completeness']['bars_full_count'],12)
        self.assertTrue(all(s['status']=='complete' for s in item['sessions']))
        self.assertEqual(item['overview']['peak_session']['key'],'close_1h')
        self.assertEqual(item['rankings']['top_pulse'][0]['code'],'510300')
        self.assertEqual(item['rankings']['top_pulse'][0]['max_pulse_5m'],5.0)
        self.assertEqual(item['rankings']['top_pulse'][0]['max_pulse_time'],'14:35')
        self.assertEqual(item['t1_verification']['verdict'],'pending')

        # 盘中预览：10:02 时午盘前/午后/尾盘应为 pending 且值为 None
        part_bars = {c:{5:6e7,10:6e7,15:6e7,20:6e7,25:6e7,30:6e7} for c in POOL}
        part_quotes = {c:dict(cum_amt=3.8e8,minute=32,quote_time='10:02:00',eligible=True,stale=False) for c in POOL}
        p_rows,p_groups = a.analyze(part_quotes,self.bases,part_bars,32)
        preview = sm.build_summary(DAY,p_rows,p_groups,self.bases,part_bars,[],[],
                                   is_final=False,generated_at=DAY+' 10:02:05',quote_time='10:02:00')
        self.assertEqual(preview['completeness']['status'],'intraday_preview')
        self.assertEqual(preview['sessions'][0]['status'],'partial')
        self.assertIsNotNone(preview['sessions'][0]['multiple'])
        for pending_s in preview['sessions'][1:]:
            self.assertEqual(pending_s['status'],'pending')
            self.assertIsNone(pending_s['multiple'])

        # T+1 核验：错日期不回填，对照组不计入，同向 confirmed / 反向 diverged
        wrong_day = [dict(trade_date='2026-01-06',previous_date='2026-01-05',code='510300',shares=100,delta_shares=5e8,est_flow_yi=20.0)]
        self.assertEqual(sm.apply_t1_verification(item,wrong_day,'2026-01-08 09:00:00')['t1_verification']['status'],'pending')
        buy_t1 = [
            dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=1000,delta_shares=2e8,est_flow_yi=8.0),
            dict(trade_date=DAY,previous_date='2026-01-06',code='588000',shares=1000,delta_shares=-9e8,est_flow_yi=-10.0),
        ]
        confirmed = sm.apply_t1_verification(item,buy_t1,'2026-01-08 09:05:00')
        self.assertEqual(confirmed['t1_verification']['verdict'],'confirmed')
        self.assertEqual(confirmed['t1_verification']['count'],1)
        self.assertAlmostEqual(confirmed['t1_verification']['delta_shares_yi'],2.0)

        sell_t1 = [dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=1000,delta_shares=-3e8,est_flow_yi=-12.0)]
        diverged = sm.apply_t1_verification(item,sell_t1,'2026-01-08 09:05:00')
        self.assertEqual(diverged['t1_verification']['verdict'],'diverged')

        self.store.save_summary(confirmed)
        loaded = self.store.load_summary(DAY)
        self.assertEqual(loaded['t1_verification']['verdict'],'confirmed')
        listed = self.store.list_summaries(10)
        self.assertEqual(len(listed),1)
        self.assertEqual(listed[0]['trade_date'],DAY)
        self.assertTrue(listed[0]['is_final'])

        md = sm.render_markdown(confirmed)
        for token in (f'# 国家队宽基 ETF 收盘总结（{DAY}）','## 二、四时段资金节奏','## 三、六大宽基复盘',
                      '510300','14:35','与盘中推断一致'):
            self.assertIn(token,md)

    def test_monitor_close_auto_save_t1_backfill_and_http_api(self):
        self.store.save_base(self.bases,DAY)
        clock = FakeClock(stamp('10:05:00'))
        feed = FakeFeed()
        m = monitor.Monitor(15,self.store,feed=feed,clock=clock)
        full_bars = {c:{DAY:{slot:(5e7 if i['is_control'] else 9e7) for slot in a.SLOTS}} for c,i in POOL.items()}

        # 盘中更新不写入终版总结
        feed.quotes_data = {c:dict(ts=stamp('10:05:00'),price=4.0,cum_amt=6e8,iopv_prem_pct=0.05) for c in POOL}
        with patch.object(m,'schedule_shares'):
            m.update(False)
        self.assertIsNone(self.store.load_summary(DAY))

        # 15:02 收到 15:00:04 收盘定格快照，自动落库终版总结
        clock.current = stamp('15:02:00')
        feed.history_data = full_bars
        feed.quotes_data = {c:dict(ts=stamp('15:00:04'),price=4.0,
                                   cum_amt=sum(full_bars[c][DAY].values()),
                                   iopv_prem_pct=0.06,active_buy_pct=62.0) for c in POOL}
        with patch.object(m,'schedule_shares'):
            m.update(False)
        saved = self.store.load_summary(DAY)
        self.assertIsNotNone(saved)
        self.assertTrue(saved['is_final'])
        self.assertEqual(saved['completeness']['status'],'complete')
        self.assertEqual(m.summaries.latest_meta()['trade_date'],DAY)

        # 次日 T+1 份额复核自动回填至当日收盘总结
        clock.current = datetime.fromisoformat('2026-01-08T09:10:00').replace(tzinfo=TZ)
        feed.share_replies = [[dict(code='510300',trade_date=DAY,previous_date='2026-01-06',shares=1000000,delta_shares=50000000)]]
        m.check_shares(datetime.fromisoformat('2026-01-08').date(),{'510300':{'prev_close':4.0}})
        verified = self.store.load_summary(DAY)
        self.assertEqual(verified['t1_verification']['status'],'verified')
        self.assertIsNotNone(m.summaries.latest_meta()['t1_verified_at'])

        # HTTP API 契约验证
        clock.current = stamp('15:05:00')
        with server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler) as http:
            http.monitor = m
            http.timeout = 0.1
            done = threading.Event()
            def serve():
                while not done.is_set():
                    http.handle_request()
            th = threading.Thread(target=serve,daemon=True)
            th.start()
            base_url = f'http://127.0.0.1:{http.server_port}'
            try:
                with urlopen(base_url+'/api/summaries',timeout=3) as res:
                    data = json.load(res)
                    self.assertEqual(len(data['items']),1)
                    self.assertEqual(data['items'][0]['trade_date'],DAY)
                with urlopen(f'{base_url}/api/summary?date={DAY}&format=md&download=1',timeout=3) as res:
                    self.assertEqual(res.headers.get_content_type(),'text/markdown')
                    self.assertIn(f'etf-summary-{DAY}.md',res.headers.get('Content-Disposition',''))
                    self.assertIn(DAY,res.read().decode('utf-8'))
                for bad_url in ('/api/summary?date=bad',f'/api/summary?date={DAY}&format=xml'):
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(base_url+bad_url,timeout=3)
                    self.assertEqual(ctx.exception.code,400)
                    ctx.exception.close()
                req = Request(base_url+'/api/summary/generate',data=b'',method='POST',
                              headers={'Sec-Fetch-Site':'cross-site'})
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req,timeout=3)
                self.assertEqual(ctx.exception.code,403)
                ctx.exception.close()
                req_ok = Request(base_url+'/api/summary/generate',data=b'',method='POST')
                with urlopen(req_ok,timeout=3) as res:
                    self.assertEqual(res.status,200)
                    body = json.load(res)
                    self.assertEqual(body['trade_date'],DAY)
                    self.assertTrue(body['is_final'])
            finally:
                done.set()
                th.join(3)

    def test_partial_close_slot240_upgrade_and_stale_protection(self):
        self.store.save_base(self.bases,DAY)
        clock = FakeClock(stamp('15:00:05'))
        feed = FakeFeed()
        m = monitor.Monitor(15,self.store,feed=feed,clock=clock)
        bars_47 = {c:{DAY:{slot:(5e7 if i['is_control'] else 8e7) for slot in range(5,240,5)}} for c,i in POOL.items()}
        bars_48 = {c:{DAY:{**bars_47[c][DAY],240:(5e7 if i['is_control'] else 8e7)}} for c,i in POOL.items()}

        # 15:00:05 仅 1 只 ETF 到达 15:00:01，其余仍在 14:59:59 -> 不应提前落库残缺终版
        partial_quotes = {c:dict(ts=stamp('14:59:59'),price=4.0,cum_amt=3.5e9) for c in POOL}
        partial_quotes['588000'] = dict(ts=stamp('15:00:01'),price=1.2,cum_amt=2.4e9)
        feed.history_data = bars_47
        feed.quotes_data = partial_quotes
        with patch.object(m,'schedule_shares'):
            m.update(False)
        self.assertIsNone(self.store.load_summary(DAY))

        # 15:00:20 全部 15 只到达 15:00:03，此时缺 slot 240 -> 先落库并把全部缺 240 标的加入 missing
        all_close_quotes = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_48[c][DAY].values()),
                                   iopv_prem_pct=0.05,active_buy_pct=60.0) for c in POOL}
        clock.current = stamp('15:00:20')
        feed.quotes_data = all_close_quotes
        with patch.object(m,'schedule_shares'):
            m.update(False)
        first = self.store.load_summary(DAY)
        self.assertIsNotNone(first)
        self.assertEqual(first['completeness']['bars_full_count'],0)
        self.assertTrue(set(sm.CORE_CODES) <= m.missing)

        # 15:00:40 补齐 slot 240 -> 自动升级为 12/12 满 48 柱完整版
        clock.current = stamp('15:00:40')
        feed.history_data = bars_48
        with patch.object(m,'schedule_shares'):
            m.update(False)
        upgraded = self.store.load_summary(DAY)
        self.assertEqual(upgraded['completeness']['bars_full_count'],12)
        self.assertEqual(upgraded['completeness']['status'],'complete')

        # 次日盘前滞后状态调用 generate_summary -> 绝不覆盖已有完整终版
        stale_snap = dict(m.state.snapshot,stale=True)
        m.state = monitor.MonitorState(stale_snap,m.state.bases,m.state.bars,m.state.minute)
        clock.current = datetime.fromisoformat('2026-01-08T09:15:00').replace(tzinfo=TZ)
        returned = m.generate_summary()
        self.assertEqual(returned['generated_at'],upgraded['generated_at'])
        self.assertEqual(self.store.load_summary(DAY)['completeness']['status'],'complete')

    def test_summary_manager_lifecycle_directly(self):
        mgr = sm.SummaryManager(self.store)
        self.assertIsNone(mgr.latest_meta())
        bars = {c:{slot:(5e7 if i['is_control'] else 8e7) for slot in a.SLOTS} for c,i in POOL.items()}
        quotes = {c:dict(cum_amt=sum(bars[c].values()),minute=240,quote_time='15:00:00',
                         price=4.0,iopv_prem_pct=0.05,eligible=True,official=True,stale=False) for c in POOL}
        rows,groups = a.analyze(quotes,self.bases,bars,240)
        state = monitor.MonitorState(dict(trade_date=DAY,quote_time='15:00:00',stale=False,etfs=rows,indices=groups),
                                     self.bases,bars,240)
        preview = mgr.get(live=True,state=state,dt=stamp('14:00:00'))
        self.assertFalse(preview['is_final'])
        self.assertIsNone(self.store.load_summary(DAY))
        saved = mgr.maybe_record_close(DAY,stamp('15:01:00'),latest=stamp('15:00:02'),stale=False,
                                       rows=rows,groups=groups,bases=self.bases,bars=bars,quote_time='15:00:00')
        self.assertTrue(saved['is_final'])
        self.assertEqual(mgr.latest_meta()['trade_date'],DAY)
        self.store.save_shares([dict(trade_date=DAY,previous_date='2026-01-06',code='510300',
                                     shares=1000,delta_shares=100000000,est_flow_yi=4.0)],'2026-01-08T09:00:00')
        verified = mgr.backfill_t1(DAY,'2026-01-08 09:00:00')
        self.assertEqual(verified['t1_verification']['status'],'verified')
        self.assertEqual(mgr.latest_meta()['t1_verified_at'],'2026-01-08 09:00:00')

    def test_summary_guards_partial_quotes_outage_upgrade_and_stale_order(self):
        self.store.save_base(self.bases,DAY)
        clock = FakeClock(stamp('15:00:05'))
        feed = FakeFeed()
        m = monitor.Monitor(15,self.store,feed=feed,clock=clock)
        bars_47 = {c:{DAY:{slot:(5e7 if i['is_control'] else 8e7) for slot in range(5,240,5)}} for c,i in POOL.items()}
        bars_48 = {c:{DAY:{**bars_47[c][DAY],240:(5e7 if i['is_control'] else 8e7)}} for c,i in POOL.items()}

        # 1. 15:00:05 全池 15 只收盘，缺第 240 槽 -> 落库 limited（12 只成交额完整）
        all_quotes = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_48[c][DAY].values()),
                             iopv_prem_pct=0.05,active_buy_pct=60.0) for c in POOL}
        feed.history_data = bars_47
        feed.quotes_data = all_quotes
        with patch.object(m,'schedule_shares'):
            m.update(False)
        s1 = self.store.load_summary(DAY)
        self.assertEqual(s1['completeness']['status'],'limited')
        self.assertAlmostEqual(s1['overview']['core_amt_yi'],12*48*0.8,places=2)

        # 2. 15:02:05 补齐 48 柱但实时接口仅返回 1 只 ETF -> 合并已落库的 15 只正式收盘快照后直接升级为 complete
        clock.current = stamp('15:02:05')
        feed.history_data = bars_48
        feed.quotes_data = {'510300':all_quotes['510300']}
        with patch.object(m,'schedule_shares'):
            m.update(False)
        s2 = self.store.load_summary(DAY)
        self.assertAlmostEqual(s2['overview']['core_amt_yi'],12*48*0.8,places=2)
        self.assertEqual(s2['completeness']['status'],'complete')
        self.assertEqual(s2['completeness']['official_close_count'],12)

        # 3. 15:02:20 全池 15 只到达 -> 保持 complete；随后 15:02:40 强制重建但仅 1 只实时 -> 绝不降级覆盖
        clock.current = stamp('15:02:20')
        feed.quotes_data = all_quotes
        with patch.object(m,'schedule_shares'):
            m.update(False)
        s3 = self.store.load_summary(DAY)
        self.assertEqual(s3['completeness']['status'],'complete')

        clock.current = stamp('15:02:40')
        feed.quotes_data = {'510300':all_quotes['510300']}
        with patch.object(m,'schedule_shares'):
            m.update(True)
        s4 = self.store.load_summary(DAY)
        self.assertEqual(s4['completeness']['status'],'complete')
        self.assertEqual(s4['completeness']['official_close_count'],12)

        # 4. 同质量下早于现有 quote_time 的旧状态不能倒退覆盖
        mgr = sm.SummaryManager(self.store)
        newer_quotes = {c:dict(all_quotes[c],ts=stamp('15:00:30'),cum_amt=sum(bars_48[c][DAY].values())+1e8) for c in POOL}
        clock.current = stamp('15:03:00')
        feed.quotes_data = newer_quotes
        with patch.object(m,'schedule_shares'):
            m.update(False)
        newer_state = m.state
        saved_new = mgr.generate(newer_state,stamp('15:03:05'))
        self.assertEqual(saved_new['quote_time'],'15:00:30')
        older_snap = dict(newer_state.snapshot,quote_time='15:00:01')
        older_state = monitor.MonitorState(older_snap,newer_state.bases,newer_state.bars,newer_state.minute)
        kept = mgr.generate(older_state,stamp('15:03:10'))
        self.assertEqual(kept['quote_time'],'15:00:30')

        # 5. 收盘后实时断流，先拉到非空 47 柱、后续再补齐第 48 柱 -> 持续重试并自动升级归档
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:00:05'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        feed2.history_data = bars_47
        feed2.quotes_data = all_quotes
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['completeness']['bars_full_count'],0)
        # 15:00:20 实时断流且历史接口仍只返回 47 柱 -> missing 不得被清空，15:00:40 仍会继续拉取
        clock2.current = stamp('15:00:20')
        feed2.history_data = bars_47
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertTrue(set(sm.CORE_CODES) <= m2.missing)
        clock2.current = stamp('15:00:40')
        feed2.history_data = bars_48
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['completeness']['bars_full_count'],12)
        self.assertEqual(store2.load_summary(DAY)['completeness']['status'],'complete')

        # 6. 滞后 14:55 行情配合完整 48 柱升级时，合并已落库的 15:00:03 正式收盘采样，保留收盘总额与盘口指标
        stale_1455_quotes = {c:dict(ts=stamp('14:55:00'),price=4.0,cum_amt=sum(bars_48[c][DAY].values())-1e8,
                                    iopv_prem_pct=-0.08,active_buy_pct=35.0) for c in POOL}
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(stamp('15:00:05'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        feed3.history_data = bars_47
        feed3.quotes_data = all_quotes
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        clock3.current = stamp('15:02:05')
        feed3.history_data = bars_48
        feed3.quotes_data = stale_1455_quotes
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        s_rec = store3.load_summary(DAY)
        expected_core_yi = 12*48*0.8
        self.assertAlmostEqual(s_rec['overview']['core_amt_yi'],expected_core_yi,places=2)
        self.assertAlmostEqual(sum(x['amt_yi'] for x in s_rec['sessions']),expected_core_yi,places=2)
        self.assertEqual(s_rec['completeness']['status'],'complete')
        self.assertAlmostEqual(s_rec['overview']['overall_iopv_prem_pct'],0.05,places=3)
        self.assertEqual(s_rec['quote_time'],'15:00:03')

        # 7. force=True 强制重建时，同质量但更早 quote_time 的旧收盘行情不得倒退覆盖
        clock3.current = stamp('15:02:20')
        feed3.quotes_data = {c:dict(all_quotes[c],ts=stamp('15:00:30'),cum_amt=sum(bars_48[c][DAY].values())+1e8) for c in POOL}
        with patch.object(m3,'schedule_shares'):
            m3.update(True)
        self.assertEqual(store3.load_summary(DAY)['quote_time'],'15:00:30')
        clock3.current = stamp('15:02:40')
        feed3.quotes_data = all_quotes  # 15:00:03 更早
        with patch.object(m3,'schedule_shares'):
            m3.update(True)
        self.assertEqual(store3.load_summary(DAY)['quote_time'],'15:00:30')

        # 8. 仅部分核心 ETF 有历史基准时，总览仍汇总全部 12 只真实成交额，但完整度不得标为 complete
        partial_bases = {'510300':self.base}
        p_bars = {c:bars_48[c][DAY] for c in POOL}
        p_quotes = {c:dict(cum_amt=sum(p_bars[c].values()),minute=240,quote_time='15:00:03',
                           price=4.0,official=True,eligible=True,stale=False) for c in POOL}
        p_rows,p_groups = a.analyze(p_quotes,partial_bases,p_bars,240)
        p_sum = sm.build_summary(DAY,p_rows,p_groups,partial_bases,p_bars,[dict(code='510300',ts_hm='15:00:03')],[],
                                 is_final=True,generated_at=DAY+' 15:05:00',quote_time='15:00:03')
        self.assertAlmostEqual(p_sum['overview']['core_amt_yi'],expected_core_yi,places=2)
        self.assertIsNone(p_sum['overview']['core_multiple'])
        self.assertEqual(p_sum['completeness']['status'],'partial_bars')
        self.assertEqual(p_sum['completeness']['core_paired_coverage'],1)

    def test_cold_hist_spread_single_etf_pulse_and_t1_conflict(self):
        # 正常倍量下仅单只小基出现 3x 脉冲不应把核心 12 只整体误判为 MARKET_WIDE
        bars = {c:{slot:5e7 for slot in a.SLOTS} for c in POOL}
        bars['560010'][100] = 1.5e8
        quotes = {c:dict(cum_amt=sum(bars[c].values()),minute=240,quote_time='15:00:00',
                         eligible=False,official=False,stale=False) for c in POOL}
        rows,groups = a.analyze(quotes,self.bases,bars,240)
        cold = sm.build_summary(DAY,rows,groups,self.bases,bars,[],[],
                                is_final=True,generated_at=DAY+' 15:10:00',quote_time='15:00:00')
        json.dumps(cold,allow_nan=False)
        self.assertEqual(cold['overview']['dominant_signal'],'NORMAL')
        # 冷启动历史补算时六大宽基仍应算出有效剪刀差
        self.assertTrue(all(g['control_spread'] is not None for g in cold['indices']))

        # T+1 主方向优先：dominant_signal=LIKELY_SELL 但某宽基为 LIKELY_BUY 时仍按 sell 核验
        conflict = dict(cold)
        conflict['overview'] = dict(cold['overview'],dominant_signal='LIKELY_SELL')
        conflict['indices'] = [dict(cold['indices'][0],signal_label='LIKELY_BUY'),*cold['indices'][1:]]
        t1_sell = [dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=100,delta_shares=-1e8,est_flow_yi=-4.0)]
        t1_buy = [dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=100,delta_shares=1e8,est_flow_yi=4.0)]
        self.assertEqual(sm.apply_t1_verification(conflict,t1_sell,'2026-01-08 09:00:00')['t1_verification']['verdict'],'confirmed')
        self.assertEqual(sm.apply_t1_verification(conflict,t1_buy,'2026-01-08 09:00:00')['t1_verification']['verdict'],'diverged')

        # 极端空值/NaN/Inf 安全
        bad_rows,bad_groups = a.analyze({}, {}, {}, 0)
        bad_rows[0]['cum_amt'] = float('nan')
        bad_rows[0]['sample_days'] = None
        safe = sm.build_summary(DAY,bad_rows,bad_groups,{},{},[],[],is_final=False,generated_at=DAY+' 09:30:00')
        json.dumps(safe,allow_nan=False)

    def test_round3_recovery_cross_day_partial_control_and_base_refresh(self):
        # 1. P1-01 遗留：14:55 正常快照 -> 实时断流 -> 15:00 满 48 柱且上证50末柱 4x 脉冲 -> 信号/异动数/榜单同步重算
        self.store.save_base(self.bases,DAY)
        clock = FakeClock(stamp('14:55:00'))
        feed = FakeFeed()
        m = monitor.Monitor(15,self.store,feed=feed,clock=clock)
        normal_47 = {c:{DAY:{slot:5e7 for slot in range(5,240,5)}} for c in POOL}
        q1455 = {c:dict(ts=stamp('14:55:00'),price=4.0,cum_amt=47*5e7,iopv_prem_pct=0.0,active_buy_pct=50.0)
                 for c in POOL}
        feed.history_data = normal_47
        feed.quotes_data = q1455
        with patch.object(m,'schedule_shares'):
            m.update(False)
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        surge_48 = {c:{DAY:{**normal_47[c][DAY],240:(2e8 if c in sse50_codes else 5e7)}} for c in POOL}
        clock.current = stamp('15:01:00')
        feed.history_data = surge_48
        feed.quotes_data = {}
        with patch.object(m,'schedule_shares'):
            m.update(False)
        s_surge = self.store.load_summary(DAY)
        sse50_item = next(g for g in s_surge['indices'] if g['code']=='SSE50')
        self.assertGreaterEqual(sse50_item['max_pulse_5m'],4.0)
        self.assertEqual(sse50_item['signal_label'],'MARKET_WIDE')
        self.assertEqual(sse50_item['anomaly_count'],len(sse50_codes))
        self.assertEqual(s_surge['rankings']['top_pulse'][0]['signal_label'],'MARKET_WIDE')

        # 2. P1-03 遗留：跨交易日断流（前一日有完整实时快照，次日全天断流先返回 47 柱再补齐 48 柱）-> 持续重试并归档次日
        next_day = '2026-01-08'
        dt2 = lambda hm: datetime.fromisoformat(f'{next_day}T{hm}+08:00')
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:01:00'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        day1_48 = {c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in POOL}
        feed2.history_data = day1_48
        feed2.quotes_data = {c:dict(ts=stamp('15:00:05'),price=4.0,cum_amt=48*5e7) for c in POOL}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        day2_47 = {c:{DAY:day1_48[c][DAY],next_day:{slot:6e7 for slot in range(5,240,5)}} for c in POOL}
        day2_48 = {c:{DAY:day1_48[c][DAY],next_day:{**day2_47[c][next_day],240:6e7}} for c in POOL}
        clock2.current = dt2('15:00:20')
        feed2.history_data = day2_47
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(m2.missing,set(POOL))
        clock2.current = dt2('15:00:40')
        feed2.history_data = day2_48
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_day2 = store2.load_summary(next_day)
        self.assertIsNotNone(s_day2)
        self.assertTrue(s_day2['is_final'])
        self.assertEqual(s_day2['completeness']['bars_full_count'],12)

        # 3. P1-06 新发现：首次 12 只正式收盘(缺末柱)后，仅 1 只正式收盘+48 柱而其余 11 只回退 14:55 -> 不得覆盖已有完整成交额
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(stamp('15:00:05'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        bars_47 = {c:{DAY:{slot:1e8 for slot in range(5,240,5)}} for c in POOL}
        close_q = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48e8,iopv_prem_pct=0.05) for c in POOL}
        feed3.history_data = bars_47
        feed3.quotes_data = close_q
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        first_amt = store3.load_summary(DAY)['overview']['core_amt_yi']
        self.assertAlmostEqual(first_amt,12*48.0,places=2)
        mixed_bars = {c:{DAY:({**bars_47[c][DAY],240:1e8} if c=='510300' else dict(bars_47[c][DAY]))} for c in POOL}
        mixed_q = {c:(close_q[c] if c=='510300' or POOL[c]['is_control']
                      else dict(ts=stamp('14:55:00'),price=4.0,cum_amt=47e8,iopv_prem_pct=0.05)) for c in POOL}
        clock3.current = stamp('15:02:05')
        feed3.history_data = mixed_bars
        feed3.quotes_data = mixed_q
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        kept = store3.load_summary(DAY)
        self.assertAlmostEqual(kept['overview']['core_amt_yi'],first_amt,places=2)
        self.assertEqual(kept['completeness']['official_close_count'],12)

        # 4. P1-07 新发现：12 只核心完整但对照组暂缺 -> 不标 complete；下一轮对照组恢复后自动升级终版并产出剪刀差与方向信号
        tmp4 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp4.cleanup)
        store4 = db.MonitorStore(tmp4.name)
        store4.init()
        store4.save_base(self.bases,DAY)
        clock4 = FakeClock(stamp('15:00:05'))
        feed4 = FakeFeed()
        m4 = monitor.Monitor(15,store4,feed=feed4,clock=clock4)
        core_only_bars = {c:{DAY:{slot:8.5e7 for slot in a.SLOTS}} for c in sm.CORE_CODES}
        core_only_q = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48*8.5e7,iopv_prem_pct=0.08,
                              active_buy_pct=65.0,ob_imbalance_pct=30.0) for c in sm.CORE_CODES}
        feed4.history_data = core_only_bars
        feed4.quotes_data = core_only_q
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        no_ctrl = store4.load_summary(DAY)
        self.assertEqual(no_ctrl['completeness']['status'],'partial_bars')
        self.assertEqual(no_ctrl['completeness']['control_coverage'],0)
        self.assertIsNone(no_ctrl['overview']['overall_spread'])
        self.assertEqual(no_ctrl['overview']['dominant_signal'],'UNKNOWN')
        full_bars = {**core_only_bars,**{c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in sm.CONTROL_CODES}}
        full_q = {**core_only_q,**{c:dict(ts=stamp('15:00:05'),price=4.0,cum_amt=48*5e7) for c in sm.CONTROL_CODES}}
        clock4.current = stamp('15:00:20')
        feed4.history_data = full_bars
        feed4.quotes_data = full_q
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        upgraded = store4.load_summary(DAY)
        self.assertEqual(upgraded['completeness']['status'],'complete')
        self.assertEqual(upgraded['completeness']['control_coverage'],len(sm.CONTROL_CODES))
        self.assertAlmostEqual(upgraded['overview']['overall_spread'],1.7,places=2)
        self.assertEqual(upgraded['overview']['dominant_signal'],'LIKELY_BUY')

        # 5. P2-03 新发现：首轮缺基准 -> 断流期间历史补齐前一日完整柱 -> 同槽位实时恢复后基准已就绪
        tmp5 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp5.cleanup)
        store5 = db.MonitorStore(tmp5.name)
        store5.init()
        clock5 = FakeClock(stamp('14:55:00'))
        feed5 = FakeFeed()
        m5 = monitor.Monitor(15,store5,feed=feed5,clock=clock5)
        feed5.history_data = {}
        feed5.quotes_data = q1455
        with patch.object(m5,'schedule_shares'):
            m5.update(False)
        self.assertEqual(m5.state.bases,{})
        prev_day = '2026-01-06'
        clock5.current = stamp('14:55:15')
        feed5.history_data = {c:{prev_day:{slot:5e7 for slot in a.SLOTS}} for c in POOL}
        feed5.quotes_data = {}
        with patch.object(m5,'schedule_shares'):
            m5.update(False)
        self.assertEqual(len(m5.state.bases),len(POOL))
        clock5.current = stamp('14:55:30')
        feed5.quotes_data = {c:dict(q1455[c],ts=stamp('14:55:30')) for c in POOL}
        with patch.object(m5,'schedule_shares'):
            m5.update(False)
        self.assertEqual(m5.state.snapshot['baseline_days'],1)
        self.assertTrue(all(r['cum_multiple'] is not None for r in m5.state.snapshot['etfs']))

    def test_round4_official_pulse_post1520_stale_day_and_batch_merge(self):
        # 1. P1-08：15:00 正式收盘时 510050 缺第 235 槽 -> 随后断流并补齐 48 柱(末柱 4x) -> 信号/异动数/脉冲榜必须同步更新
        self.store.save_base(self.bases,DAY)
        clock = FakeClock(stamp('15:00:05'))
        feed = FakeFeed()
        m = monitor.Monitor(15,self.store,feed=feed,clock=clock)
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        bars_full = {c:{DAY:{slot:(2e8 if c in sse50_codes and slot==240 else 5e7) for slot in a.SLOTS}} for c in POOL}
        bars_missing_235 = {c:{DAY:{k:v for k,v in bars_full[c][DAY].items() if not (c=='510050' and k==235)}} for c in POOL}
        close_q = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_full[c][DAY].values()),
                          iopv_prem_pct=0.0,active_buy_pct=50.0) for c in POOL}
        feed.history_data = bars_missing_235
        feed.quotes_data = close_q
        with patch.object(m,'schedule_shares'):
            m.update(False)
        clock.current = stamp('15:01:00')
        feed.history_data = bars_full
        feed.quotes_data = {}
        with patch.object(m,'schedule_shares'):
            m.update(False)
        s_p8 = self.store.load_summary(DAY)
        self.assertEqual(s_p8['completeness']['status'],'complete')
        sse50_item = next(g for g in s_p8['indices'] if g['code']=='SSE50')
        self.assertGreaterEqual(sse50_item['max_pulse_5m'],4.0)
        self.assertEqual(sse50_item['signal_label'],'MARKET_WIDE')
        self.assertEqual(sse50_item['anomaly_count'],len(sse50_codes))
        self.assertEqual(s_p8['rankings']['top_pulse'][0]['signal_label'],'MARKET_WIDE')

        # 2. P1-03 遗留：15:20 后仍缺末柱时保留每 5 分钟低频补柱重试，补齐后自动归档
        next_day = '2026-01-08'
        dt2 = lambda hm: datetime.fromisoformat(f'{next_day}T{hm}+08:00')
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:01:00'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        day1_48 = {c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in POOL}
        feed2.history_data = day1_48
        feed2.quotes_data = {c:dict(ts=stamp('15:00:05'),price=4.0,cum_amt=48*5e7) for c in POOL}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        day2_47 = {c:{DAY:day1_48[c][DAY],next_day:{slot:6e7 for slot in range(5,240,5)}} for c in POOL}
        day2_48 = {c:{DAY:day1_48[c][DAY],next_day:{**day2_47[c][next_day],240:6e7}} for c in POOL}
        clock2.current = dt2('15:19:50')
        feed2.history_data = day2_47
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        clock2.current = dt2('15:20:05')
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertIsNone(store2.load_summary(next_day))
        clock2.current = dt2('15:25:05')
        feed2.history_data = day2_48
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_post = store2.load_summary(next_day)
        self.assertIsNotNone(s_post)
        self.assertEqual(s_post['completeness']['bars_full_count'],12)

        # 3. P1-09：次日实时接口持续返回昨日旧收盘行情，但历史接口已补齐次日 48 柱 -> 新交易日历史接管并自动归档
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(dt2('15:05:00'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        feed3.history_data = day2_48
        feed3.quotes_data = {c:dict(ts=stamp('15:00:05'),price=4.0,cum_amt=48*5e7) for c in POOL}
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        self.assertEqual(m3.state.snapshot['trade_date'],next_day)
        s_p9 = store3.load_summary(next_day)
        self.assertIsNotNone(s_p9)
        self.assertTrue(s_p9['is_final'])

        # 4. P1-07 遗留 + P2-04 + P2-05：分批恢复对照组保留已落库 12 只核心正式收盘；回退盘口不覆盖已确认收盘指标；部分覆盖诚实标注
        tmp4 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp4.cleanup)
        store4 = db.MonitorStore(tmp4.name)
        store4.init()
        store4.save_base(self.bases,DAY)
        clock4 = FakeClock(stamp('15:00:05'))
        feed4 = FakeFeed()
        m4 = monitor.Monitor(15,store4,feed=feed4,clock=clock4)
        core_bars = {c:{DAY:{slot:8.5e7 for slot in a.SLOTS}} for c in sm.CORE_CODES}
        ctrl_bars = {c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in sm.CONTROL_CODES}
        core_q = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48*8.5e7,iopv_prem_pct=0.08,
                         active_buy_pct=65.0,ob_imbalance_pct=30.0) for c in sm.CORE_CODES}
        ctrl_q = {c:dict(ts=stamp('15:00:06'),price=4.0,cum_amt=48*5e7) for c in sm.CONTROL_CODES}
        feed4.history_data = core_bars
        feed4.quotes_data = core_q
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        self.assertEqual(store4.load_summary(DAY)['completeness']['status'],'partial_bars')
        # 下一轮仅返回 3 只对照组正式行情 + 完整 15 只历史 -> 合并 DB 核心快照，直接升级为 complete
        clock4.current = stamp('15:00:20')
        feed4.history_data = {**core_bars,**ctrl_bars}
        feed4.quotes_data = ctrl_q
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        merged = store4.load_summary(DAY)
        self.assertEqual(merged['completeness']['status'],'complete')
        self.assertEqual(merged['completeness']['official_close_count'],12)
        self.assertEqual(merged['completeness']['control_coverage'],len(sm.CONTROL_CODES))
        self.assertAlmostEqual(merged['overview']['overall_spread'],1.7,places=2)
        self.assertEqual(merged['overview']['dominant_signal'],'LIKELY_BUY')
        self.assertAlmostEqual(merged['overview']['overall_iopv_prem_pct'],0.08,places=3)

        # P2-05：仅 1/12 核心确认全天成交额时 Markdown 与覆盖指标明确标注 1/12 而非“核心 12 只成交额”
        one_q = {'510300':dict(cum_amt=48e8,minute=240,quote_time='15:00:03',price=4.0,official=True,eligible=True,stale=False)}
        one_rows,one_groups = a.analyze(one_q,self.bases,{},240)
        partial_sum = sm.build_summary(DAY,one_rows,one_groups,self.bases,{},[],[],
                                       is_final=True,generated_at=DAY+' 15:02:00',quote_time='15:00:03')
        md = sm.render_markdown(partial_sum)
        self.assertIn('核心已确认成交额（1/12 只）',md)
        self.assertNotIn('| 核心 12 只成交额 |',md)

    def test_round5_post1520_probe_base_refresh_batch_close_and_upsert(self):
        # 1. P1-10 + P2-07：15:19-15:20 仅返回昨日完整数据时，15:20 后按 5 分钟桶低频探测，不 15s 刷接口且 15:25 补齐后归档
        next_day = '2026-01-08'
        dt2 = lambda hm: datetime.fromisoformat(f'{next_day}T{hm}+08:00')
        tmp1 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1.cleanup)
        store1 = db.MonitorStore(tmp1.name)
        store1.init()
        store1.save_base(self.bases,DAY)
        day1_48 = {c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in POOL}
        day2_48 = {c:{DAY:day1_48[c][DAY],next_day:{slot:6e7 for slot in a.SLOTS}} for c in POOL}
        hist_calls = []

        class CountingFeed(FakeFeed):
            def histories(self, codes, short):
                hist_calls.append(tuple(codes))
                return super().histories(codes, short)

        clock1 = FakeClock(stamp('15:01:00'))
        feed1 = CountingFeed()
        m1 = monitor.Monitor(15,store1,feed=feed1,clock=clock1)
        feed1.history_data = day1_48
        feed1.quotes_data = {c:dict(ts=stamp('15:00:05'),price=4.0,cum_amt=48*5e7) for c in POOL}
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        hist_calls.clear()
        # 次日 15:19:50 和 15:20:05 实时与历史都只返回昨日数据
        for hm in ('15:19:50','15:20:05'):
            clock1.current = dt2(hm)
            with patch.object(m1,'schedule_shares'):
                m1.update(False)
        calls_at_1520 = len(hist_calls)
        # P2-07：15:20:20、15:20:35 即使历史返回空也必须遵守 5 分钟低频桶，不得 15s 连续刷接口
        feed1.history_data = {}
        for hm in ('15:20:20','15:20:35'):
            clock1.current = dt2(hm)
            with patch.object(m1,'schedule_shares'):
                m1.update(False)
        self.assertEqual(len(hist_calls),calls_at_1520)
        # P1-10：15:25:05 触发下个 5 分钟低频探测，恢复当日完整数据并自动归档
        clock1.current = dt2('15:25:05')
        feed1.history_data = day2_48
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        self.assertEqual(len(hist_calls),calls_at_1520+1)
        self.assertIsNotNone(store1.load_summary(next_day))
        # 已完整归档后 15:30:05 停止请求
        clock1.current = dt2('15:30:05')
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        self.assertEqual(len(hist_calls),calls_at_1520+1)

        # 2. P1-11：正式收盘已有 1 日基准，断流补柱同时新增更低历史基准日 -> 终版按新基准重算倍量与样本天数
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        clock2 = FakeClock(stamp('15:00:05'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        d_prev1 = '2026-01-06'
        d_prev2 = '2026-01-05'
        bars_prev1 = {c:{d_prev1:{slot:1e8 for slot in a.SLOTS},DAY:{slot:1e8 for slot in range(5,240,5)}} for c in POOL}
        close_q2 = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48e8,iopv_prem_pct=0.0,active_buy_pct=50.0) for c in POOL}
        feed2.history_data = bars_prev1
        feed2.quotes_data = close_q2
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['completeness']['baseline_days'],1)
        self.assertAlmostEqual(store2.load_summary(DAY)['overview']['core_multiple'],1.0,places=2)
        # 断流期间历史补齐第 240 槽并新增更低成交额基准日 d_prev2 (2e7/slot -> 2日均值中位数 6e7/slot -> 1.67x)
        bars_prev2_full = {c:{d_prev2:{slot:2e7 for slot in a.SLOTS},d_prev1:{slot:1e8 for slot in a.SLOTS},
                              DAY:{slot:1e8 for slot in a.SLOTS}} for c in POOL}
        clock2.current = stamp('15:01:00')
        feed2.history_data = bars_prev2_full
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_rebased = store2.load_summary(DAY)
        self.assertEqual(s_rebased['completeness']['baseline_days'],2)
        self.assertAlmostEqual(s_rebased['overview']['core_multiple'],1e8/6e7,places=2)
        self.assertEqual(s_rebased['overview']['dominant_signal'],'MARKET_WIDE')

        # 3. P1-12：15:00 首批 12 只核心正式收盘(缺末柱)，15:02 仅返回 3 只对照组正式收盘 -> 合并已落库快照并归档 limited
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(stamp('15:00:05'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        bars_47 = {c:{DAY:{slot:5e7 for slot in range(5,240,5)}} for c in POOL}
        core_q3 = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48*5e7) for c in sm.CORE_CODES}
        ctrl_q3 = {c:dict(ts=stamp('15:02:01'),price=4.0,cum_amt=48*5e7) for c in sm.CONTROL_CODES}
        feed3.history_data = bars_47
        feed3.quotes_data = core_q3
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        self.assertIsNone(store3.load_summary(DAY))
        clock3.current = stamp('15:02:05')
        feed3.quotes_data = ctrl_q3
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        s_batch = store3.load_summary(DAY)
        self.assertIsNotNone(s_batch)
        self.assertEqual(s_batch['completeness']['status'],'limited')
        self.assertEqual(s_batch['completeness']['official_close_count'],12)
        self.assertEqual(s_batch['completeness']['official_control_count'],3)

        # 4. P1-13：首轮核心正式收盘+全池 48 柱(对照组仅靠历史柱)，下轮仅迟到对照组正式收盘价微调 -> 自动升级终版
        tmp4 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp4.cleanup)
        store4 = db.MonitorStore(tmp4.name)
        store4.init()
        store4.save_base(self.bases,DAY)
        clock4 = FakeClock(stamp('15:00:05'))
        feed4 = FakeFeed()
        m4 = monitor.Monitor(15,store4,feed=feed4,clock=clock4)
        # 核心 1.60x，历史对照组 1.275x -> spread=1.2549 (>=1.25, LIKELY_BUY)
        bars_p13 = {c:{DAY:{slot:(8e7 if not POOL[c]['is_control'] else 6.375e7) for slot in a.SLOTS}} for c in POOL}
        core_q4 = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48*8e7,iopv_prem_pct=0.08,
                          active_buy_pct=65.0,ob_imbalance_pct=30.0) for c in sm.CORE_CODES}
        feed4.history_data = bars_p13
        feed4.quotes_data = core_q4
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        first_p13 = store4.load_summary(DAY)
        self.assertEqual(first_p13['overview']['dominant_signal'],'LIKELY_BUY')
        self.assertEqual(first_p13['completeness']['official_control_count'],0)
        # 下轮迟到的对照组正式收盘成交额略高 (1.29x -> spread=1.2403 < 1.25, MARKET_WIDE)
        clock4.current = stamp('15:00:20')
        feed4.quotes_data = {c:dict(ts=stamp('15:00:08'),price=4.0,cum_amt=48*6.45e7) for c in sm.CONTROL_CODES}
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        upgraded_p13 = store4.load_summary(DAY)
        self.assertEqual(upgraded_p13['completeness']['official_control_count'],3)
        self.assertLess(upgraded_p13['overview']['overall_spread'],1.25)
        self.assertEqual(upgraded_p13['overview']['dominant_signal'],'MARKET_WIDE')

        # 5. P2-08：同时间戳残缺快照 UPSERT 不抹掉已确认盘口；正式快照缺字段时不混入更旧 14:55 盘口
        tmp5 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp5.cleanup)
        store5 = db.MonitorStore(tmp5.name)
        store5.init()
        row_full = dict(code='510300',price=4.0,pct_chg=0.5,cum_amt=48e8,iopv=3.99,iopv_prem_pct=0.08,
                        active_buy_pct=65.0,ob_imbalance_pct=20.0,cum_multiple=1.6,pulse_5m_multiple=None,
                        direction_score=40.0,signal_label='LIKELY_BUY',excess_amt_yi=10.0,summary='ok',
                        quote_time='15:00:03',official=True,stale=False)
        row_partial = dict(row_full,active_buy_pct=None,iopv_prem_pct=None)
        store5.record(DAY,'15:00:03',[row_full],[])
        store5.record(DAY,'15:00:03',[row_partial],[])
        saved_snap = store5.snapshots_for_date(DAY)[0]
        self.assertAlmostEqual(saved_snap['active_buy_pct'],65.0,places=2)
        self.assertAlmostEqual(saved_snap['iopv_prem_pct'],0.08,places=3)
        # 若 DB 中该正式快照本身缺 active_buy_pct，则合并 14:55 回退行时绝不残留 14:55 的 30%
        snap_missing_ab = [dict(saved_snap,active_buy_pct=None)]
        stale_row = dict(POOL['510300'],quote_time='14:55:00',official=False,cum_amt=47e8,active_buy_pct=30.0)
        enriched,_,_ = sm._enrich_rows([stale_row],self.bases,{},snap_missing_ab,True)
        self.assertIsNone(enriched[0]['active_buy_pct'])

        # 6. P2-09：DB 仅有 09:35 正式快照，14:55 冷启动历史兜底预览时总览与宽基/时段保持一致(不被 09:35 覆盖)
        early_snaps = [dict(code=c,ts_hm='09:35:00',price=4.0,cum_amt=5e7,cum_multiple=1.0,
                            iopv_prem_pct=0.01,direction_score=5.0) for c in POOL]
        hist_47 = {c:{slot:5e7 for slot in range(5,240,5)} for c in POOL}
        hist_q = monitor.historical_quotes(hist_47)
        h_rows,h_groups = a.analyze(hist_q,self.bases,hist_47,235)
        preview = sm.build_summary(DAY,h_rows,h_groups,self.bases,hist_47,early_snaps,[],
                                   is_final=False,generated_at=DAY+' 14:55:30',quote_time='14:55:00')
        idx_sum = sum(g['cum_amt_yi'] for g in preview['indices'])
        self.assertAlmostEqual(preview['overview']['core_amt_yi'],idx_sum,places=2)
        self.assertAlmostEqual(preview['overview']['core_amt_yi'],12*47*0.5,places=2)

    def test_round6_pulse_rebaseline_official_revision_and_preview_alignment(self):
        # 1. P1-14：断流补柱同时新增末柱更高的基准日 -> 48 柱终版脉冲仅按最新基准重算，不残留旧基准实时脉冲
        tmp1 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1.cleanup)
        store1 = db.MonitorStore(tmp1.name)
        store1.init()
        clock1 = FakeClock(stamp('15:00:05'))
        feed1 = FakeFeed()
        m1 = monitor.Monitor(15,store1,feed=feed1,clock=clock1)
        d_prev1 = '2026-01-06'
        d_prev2 = '2026-01-05'
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        # 原基准 1 日每柱 1e8；当日 47 柱每柱 1e8，末柱 3e8 -> 首轮实时脉冲=3.0x
        day_47 = {c:{slot:1e8 for slot in range(5,240,5)} for c in POOL}
        day_48 = {c:{**day_47[c],240:(3e8 if c in sse50_codes else 1e8)} for c in POOL}
        feed1.history_data = {c:{d_prev1:{slot:1e8 for slot in a.SLOTS},DAY:day_47[c]} for c in POOL}
        feed1.quotes_data = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(day_48[c].values()),
                                    iopv_prem_pct=0.0,active_buy_pct=50.0) for c in POOL}
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        # 断流补齐第 240 槽并新增基准日 d_prev2（末柱 3e8 -> 两日中位数 2e8 -> 新末柱脉冲 3e8/2e8 = 1.5x）
        clock1.current = stamp('15:01:00')
        feed1.history_data = {c:{
            d_prev2:{slot:(3e8 if slot==240 else 9e7) for slot in a.SLOTS},
            d_prev1:{slot:1e8 for slot in a.SLOTS},
            DAY:day_48[c],
        } for c in POOL}
        feed1.quotes_data = {}
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s_auto = store1.load_summary(DAY)
        sse50_auto = next(g for g in s_auto['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(sse50_auto['max_pulse_5m'],1.5,places=2)
        self.assertEqual(sse50_auto['signal_label'],'NORMAL')

        # 2. P1-15：对照组均已正式收盘后，后续更新正式成交额(15:00:30 > 15:00:03)或仅对照组基准天数增加 -> 自动升级终版
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:00:05'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        bars_p15 = {c:{DAY:{slot:(8e7 if not POOL[c]['is_control'] else 6.375e7) for slot in a.SLOTS}} for c in POOL}
        q_first = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_p15[c][DAY].values()),
                          iopv_prem_pct=0.08,active_buy_pct=65.0,ob_imbalance_pct=30.0) for c in POOL}
        feed2.history_data = bars_p15
        feed2.quotes_data = q_first
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['overview']['dominant_signal'],'LIKELY_BUY')
        # 15:00:30 对照组正式收盘成交额微调 (1.29x -> spread=1.2403 < 1.25 -> MARKET_WIDE)
        clock2.current = stamp('15:00:35')
        feed2.quotes_data = {c:(dict(q_first[c],ts=stamp('15:00:30'),cum_amt=48*6.45e7)
                                if POOL[c]['is_control'] else q_first[c]) for c in POOL}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_rev = store2.load_summary(DAY)
        self.assertEqual(s_rev['quote_time'],'15:00:30')
        self.assertLess(s_rev['overview']['overall_spread'],1.25)
        self.assertEqual(s_rev['overview']['dominant_signal'],'MARKET_WIDE')
        # 仅对照组新增 1 个历史基准日也应提升 summary_quality 并自动升级终版
        ctrl_b1 = {c:(self.base if not POOL[c]['is_control']
                      else a.baseline({d_prev1:{slot:5e7 for slot in a.SLOTS}},DAY)) for c in POOL}
        ctrl_b2 = {c:(self.base if not POOL[c]['is_control']
                      else a.baseline({d_prev2:{slot:3e7 for slot in a.SLOTS},
                                       d_prev1:{slot:5e7 for slot in a.SLOTS}},DAY)) for c in POOL}
        tmp2b = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2b.cleanup)
        store2b = db.MonitorStore(tmp2b.name)
        store2b.init()
        mgr2b = sm.SummaryManager(store2b)
        b_day = {c:bars_p15[c][DAY] for c in POOL}
        q_raw = {c:dict(cum_amt=sum(b_day[c].values()),minute=240,quote_time='15:00:03',price=4.0,
                        official=True,eligible=True,stale=False,iopv_prem_pct=0.08,active_buy_pct=65.0) for c in POOL}
        r1,g1 = a.analyze(q_raw,ctrl_b1,b_day,240)
        s_cb1 = mgr2b.maybe_record_close(DAY,stamp('15:01:00'),latest=stamp('15:00:03'),stale=False,
                                         rows=r1,groups=g1,bases=ctrl_b1,bars=b_day,quote_time='15:00:03')
        self.assertEqual(s_cb1['completeness']['control_baseline_days'],1)
        r2,g2 = a.analyze(q_raw,ctrl_b2,b_day,240)
        s_cb2 = mgr2b.maybe_record_close(DAY,stamp('15:01:20'),latest=stamp('15:00:03'),stale=False,
                                         rows=r2,groups=g2,bases=ctrl_b2,bars=b_day,quote_time='15:00:03')
        self.assertEqual(s_cb2['completeness']['control_baseline_days'],2)
        self.assertLess(s_cb2['overview']['overall_spread'],s_cb1['overview']['overall_spread'])

        # 3. P2-10：已落库 15:00:30 正式快照缺盘口，后续回退 15:00:03(含旧盘口 30%/-80) -> 终版宽基绝不从原始分组回填旧盘口
        snaps_1530 = [dict(code=c,ts_hm='15:00:30',price=4.0,cum_amt=48*5e7,cum_multiple=1.0,
                           iopv_prem_pct=None,active_buy_pct=None,ob_imbalance_pct=None,direction_score=None)
                      for c in POOL]
        q_old = {c:dict(cum_amt=48*5e7,minute=240,quote_time='15:00:03',price=4.0,official=True,eligible=True,
                        stale=False,iopv_prem_pct=-0.1,active_buy_pct=30.0,ob_imbalance_pct=-40.0) for c in POOL}
        bars_norm = {c:{slot:5e7 for slot in a.SLOTS} for c in POOL}
        old_rows,old_groups = a.analyze(q_old,self.bases,bars_norm,240)
        s_p10 = sm.build_summary(DAY,old_rows,old_groups,self.bases,bars_norm,snaps_1530,[],
                                 is_final=True,generated_at=DAY+' 15:01:00',quote_time='15:00:03')
        for g in s_p10['indices']:
            self.assertIsNone(g['active_buy_pct'])
            self.assertIsNone(g['direction_score'])
            self.assertIsNone(g['iopv_prem_pct'])

        # 4. P2-11：冷启动历史截至 14:55，DB 已有更新的 14:56 正式快照 -> 盘中预览总览、宽基、四时段成交额完全一致
        hist_47 = {c:{slot:5e7 for slot in range(5,240,5)} for c in POOL}
        snaps_1456 = [dict(code=c,ts_hm='14:56:00',price=4.0,cum_amt=47*5e7+1e7,cum_multiple=1.0,
                           iopv_prem_pct=0.02,direction_score=10.0) for c in POOL]
        h_rows,h_groups = a.analyze(monitor.historical_quotes(hist_47),self.bases,hist_47,235)
        preview = sm.build_summary(DAY,h_rows,h_groups,self.bases,hist_47,snaps_1456,[],
                                   is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:55:00')
        expected_yi = 12*(47*0.5+0.1)
        self.assertEqual(preview['quote_time'],'14:56:00')
        self.assertAlmostEqual(preview['overview']['core_amt_yi'],expected_yi,places=2)
        self.assertAlmostEqual(sum(g['cum_amt_yi'] for g in preview['indices']),expected_yi,places=2)
        self.assertAlmostEqual(sum(s['amt_yi'] for s in preview['sessions'] if s['amt_yi'] is not None),expected_yi,places=2)

    def test_round7_staggered_revision_missing_base_sessions_and_preview_pulse(self):
        # 1. P1-15 遗留：核心已到 15:00:40，对照组从 15:00:03 错峰修正至 15:00:30 -> 自动升级终版
        tmp1 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1.cleanup)
        store1 = db.MonitorStore(tmp1.name)
        store1.init()
        store1.save_base(self.bases,DAY)
        clock1 = FakeClock(stamp('15:00:45'))
        feed1 = FakeFeed()
        m1 = monitor.Monitor(15,store1,feed=feed1,clock=clock1)
        bars_all = {c:{DAY:{slot:(8e7 if not POOL[c]['is_control'] else 6.375e7) for slot in a.SLOTS}} for c in POOL}
        q_stagger1 = {c:dict(
            ts=stamp('15:00:40' if not POOL[c]['is_control'] else '15:00:03'),
            price=4.0,cum_amt=sum(bars_all[c][DAY].values()),
            iopv_prem_pct=0.08,active_buy_pct=65.0,ob_imbalance_pct=30.0,
        ) for c in POOL}
        feed1.history_data = bars_all
        feed1.quotes_data = q_stagger1
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s1 = store1.load_summary(DAY)
        self.assertEqual(s1['quote_time'],'15:00:40')
        self.assertEqual(s1['overview']['dominant_signal'],'LIKELY_BUY')
        # 对照组错峰修正至 15:00:30（全池最大 quote_time 仍是 15:00:40），仍应自动升级终版
        clock1.current = stamp('15:01:00')
        feed1.quotes_data = {c:(dict(q_stagger1[c],ts=stamp('15:00:30'),cum_amt=48*6.45e7)
                                if POOL[c]['is_control'] else q_stagger1[c]) for c in POOL}
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s2 = store1.load_summary(DAY)
        self.assertLess(s2['overview']['overall_spread'],1.25)
        self.assertEqual(s2['overview']['dominant_signal'],'MARKET_WIDE')
        self.assertEqual(s2['completeness']['official_quote_times'][sm.CONTROL_CODES[0]],'15:00:30')

        # 2. P2-11 遗留：510050 缺少基准时，四时段实际成交额仍与总览、六大宽基一致，且基准缺失时段倍量/超额置空
        hist_47 = {c:{slot:5e7 for slot in range(5,240,5)} for c in POOL}
        snaps_1456 = [dict(code=c,ts_hm='14:56:00',price=4.0,cum_amt=47*5e7+1e7,cum_multiple=1.0,
                           iopv_prem_pct=0.02,direction_score=10.0) for c in POOL]
        partial_bases = {c:b for c,b in self.bases.items() if c!='510050'}
        h_rows,h_groups = a.analyze(monitor.historical_quotes(hist_47),partial_bases,hist_47,235)
        preview_nb = sm.build_summary(DAY,h_rows,h_groups,partial_bases,hist_47,snaps_1456,[],
                                      is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:55:00')
        expected_yi = 12*(47*0.5+0.1)
        self.assertAlmostEqual(preview_nb['overview']['core_amt_yi'],expected_yi,places=2)
        self.assertAlmostEqual(sum(g['cum_amt_yi'] for g in preview_nb['indices']),expected_yi,places=2)
        self.assertAlmostEqual(sum(s['amt_yi'] for s in preview_nb['sessions'] if s['amt_yi'] is not None),expected_yi,places=2)
        self.assertTrue(all(s['multiple'] is None for s in preview_nb['sessions']))

        # 3. P2-12 新增：冷启动历史截至 14:55，DB 已有 14:56 正式快照且上证50 产生 4x 脉冲（无预警）-> 冷启动预览恢复宽基脉冲与信号
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        # 14:56 = minute 236 (1/5 of slot 240); base bar = 5e7 -> scaled_ref = 1e7 -> delta 4e7 = 4.0x pulse
        snaps_pulse = [dict(
            code=c,ts_hm='14:56:00',price=4.0,
            cum_amt=47*5e7+(4e7 if c in sse50_codes else 1e7),
            cum_multiple=1.0,pulse_5m_multiple=(4.0 if c in sse50_codes else 1.0),
            iopv_prem_pct=0.0,direction_score=0.0,
        ) for c in POOL]
        p_rows,p_groups = a.analyze(monitor.historical_quotes(hist_47),self.bases,hist_47,235)
        preview_p = sm.build_summary(DAY,p_rows,p_groups,self.bases,hist_47,snaps_pulse,[],
                                     is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:55:00')
        sse50_p = next(g for g in preview_p['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(sse50_p['max_pulse_5m'],4.0,places=2)
        self.assertEqual(sse50_p['signal_label'],'MARKET_WIDE')
        self.assertEqual(sse50_p['anomaly_count'],len(sse50_codes))

    def test_round8_partial_bars_pulse_future_ts_missing_base_and_peak_decay(self):
        # 1. P1-16：仅 47 柱时首轮全池正式收盘(上证50末窗 4x 脉冲，无预警)，下轮仅返回更新对照组 -> 保留 4x 宽基脉冲与信号
        tmp1 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1.cleanup)
        store1 = db.MonitorStore(tmp1.name)
        store1.init()
        store1.save_base(self.bases,DAY)
        clock1 = FakeClock(stamp('15:00:05'))
        feed1 = FakeFeed()
        m1 = monitor.Monitor(15,store1,feed=feed1,clock=clock1)
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        bars_47 = {c:{DAY:{slot:5e7 for slot in range(5,240,5)}} for c in POOL}
        q_p16 = {c:dict(
            ts=stamp('15:00:03'),price=4.0,
            cum_amt=47*5e7+(2e8 if c in sse50_codes else 5e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        feed1.history_data = bars_47
        feed1.quotes_data = q_p16
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s_first = store1.load_summary(DAY)
        self.assertAlmostEqual(next(g for g in s_first['indices'] if g['code']=='SSE50')['max_pulse_5m'],4.0,places=2)
        clock1.current = stamp('15:00:25')
        feed1.quotes_data = {c:dict(q_p16[c],ts=stamp('15:00:20'),cum_amt=48*5.1e7) for c in sm.CONTROL_CODES}
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s_next = store1.load_summary(DAY)
        sse50_n = next(g for g in s_next['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(sse50_n['max_pulse_5m'],4.0,places=2)
        self.assertEqual(sse50_n['signal_label'],'MARKET_WIDE')
        self.assertEqual(sse50_n['anomaly_count'],len(sse50_codes))

        # 2. P1-17：非正式未来时间戳(15:00:50 > now 15:00:45)不得触发误写，也不得阻断后续 15:00:30 有效对照组修正
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:00:45'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        bars_all = {c:{DAY:{slot:(8e7 if not POOL[c]['is_control'] else 6.375e7) for slot in a.SLOTS}} for c in POOL}
        q_ok = {c:dict(
            ts=stamp('15:00:40' if not POOL[c]['is_control'] else '15:00:03'),
            price=4.0,cum_amt=sum(bars_all[c][DAY].values()),
            iopv_prem_pct=0.08,active_buy_pct=65.0,ob_imbalance_pct=30.0,
        ) for c in POOL}
        feed2.history_data = bars_all
        feed2.quotes_data = q_ok
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        gen_before = store2.load_summary(DAY)['generated_at']
        # 本机 15:00:45 收到一条未来时间戳 15:00:50（非正式）
        clock2.current = stamp('15:00:46')
        feed2.quotes_data = {**q_ok,'510300':dict(q_ok['510300'],ts=stamp('15:00:50'))}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['generated_at'],gen_before)
        self.assertEqual(store2.load_summary(DAY)['quote_time'],'15:00:40')
        # 随后恢复正常并收到对照组 15:00:30 修正 -> 正常升级为 MARKET_WIDE
        clock2.current = stamp('15:01:00')
        feed2.quotes_data = {c:(dict(q_ok[c],ts=stamp('15:00:30'),cum_amt=48*6.45e7)
                                if POOL[c]['is_control'] else q_ok[c]) for c in POOL}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['overview']['dominant_signal'],'MARKET_WIDE')

        # 3. P2-13：510050 缺少当前基准但 DB 快照带 cum_multiple=1.0 -> 绝不反推基准，总览与上证50倍量置空、配对覆盖=11
        hist_47 = {c:{slot:5e7 for slot in range(5,240,5)} for c in POOL}
        snaps_1456 = [dict(code=c,ts_hm='14:56:00',price=4.0,cum_amt=47*5e7+1e7,cum_multiple=1.0,
                           iopv_prem_pct=0.02,direction_score=10.0) for c in POOL]
        partial_bases = {c:b for c,b in self.bases.items() if c!='510050'}
        h_rows,h_groups = a.analyze(monitor.historical_quotes(hist_47),partial_bases,hist_47,235)
        preview_nb = sm.build_summary(DAY,h_rows,h_groups,partial_bases,hist_47,snaps_1456,[],
                                      is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:55:00')
        self.assertEqual(preview_nb['completeness']['core_paired_coverage'],11)
        self.assertIsNone(preview_nb['overview']['core_multiple'])
        self.assertIsNone(next(g for g in preview_nb['indices'] if g['code']=='SSE50')['cum_multiple'])

        # 4. P2-14：10:00 曾有 4x 脉冲，14:56 当前窗口回落至 1x -> 实时与冷启动预览信号均为 NORMAL/0，峰值均为 4x
        bars_peak = {c:{slot:(2e8 if c in sse50_codes and slot==30 else 5e7) for slot in range(5,240,5)} for c in POOL}
        snaps_calm = [dict(
            code=c,ts_hm='14:56:00',price=4.0,
            cum_amt=sum(bars_peak[c].values())+1e7,
            cum_multiple=1.0,pulse_5m_multiple=1.0,
            iopv_prem_pct=0.0,direction_score=0.0,
        ) for c in POOL]
        q_live = {c:dict(cum_amt=sum(bars_peak[c].values())+1e7,minute=236,quote_time='14:56:00',
                         price=4.0,official=True,eligible=True,stale=False,iopv_prem_pct=0.0) for c in POOL}
        live_rows,live_groups = a.analyze(q_live,self.bases,bars_peak,236)
        cold_rows,cold_groups = a.analyze(monitor.historical_quotes(bars_peak),self.bases,bars_peak,235)
        p_live = sm.build_summary(DAY,live_rows,live_groups,self.bases,bars_peak,snaps_calm,[],
                                  is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:56:00')
        p_cold = sm.build_summary(DAY,cold_rows,cold_groups,self.bases,bars_peak,snaps_calm,[],
                                  is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:55:00')
        g_live = next(g for g in p_live['indices'] if g['code']=='SSE50')
        g_cold = next(g for g in p_cold['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(g_live['max_pulse_5m'],4.0,places=2)
        self.assertAlmostEqual(g_cold['max_pulse_5m'],4.0,places=2)
        self.assertEqual(g_live['signal_label'],'NORMAL')
        self.assertEqual(g_cold['signal_label'],'NORMAL')
        self.assertEqual(g_live['anomaly_count'],0)
        self.assertEqual(g_cold['anomaly_count'],0)

    def test_round9_content_diff_47bar_rebaseline_pure_hist_and_preview_overview(self):
        # 1. P1-18：同时间戳下 46->47 补柱解锁 4x 脉冲 & 同时间戳对照组成交额修正均能自动升级，且重复行情幂等
        tmp1 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1.cleanup)
        store1 = db.MonitorStore(tmp1.name)
        store1.init()
        store1.save_base(self.bases,DAY)
        clock1 = FakeClock(stamp('15:00:05'))
        feed1 = FakeFeed()
        m1 = monitor.Monitor(15,store1,feed=feed1,clock=clock1)
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        bars_46 = {c:{DAY:{slot:5e7 for slot in range(5,235,5)}} for c in POOL}
        bars_47 = {c:{DAY:{**bars_46[c][DAY],235:5e7}} for c in POOL}
        q_same_ts = {c:dict(
            ts=stamp('15:00:03'),price=4.0,
            cum_amt=47*5e7+(2e8 if c in sse50_codes else 5e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        feed1.history_data = bars_46
        feed1.quotes_data = q_same_ts
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        self.assertEqual(next(g for g in store1.load_summary(DAY)['indices'] if g['code']=='SSE50')['signal_label'],'NORMAL')
        # 补齐第 47 柱（时间戳仍为 15:00:03）-> 自动升级并识别 4x 脉冲
        clock1.current = stamp('15:00:20')
        feed1.history_data = bars_47
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s_47 = store1.load_summary(DAY)
        sse50_47 = next(g for g in s_47['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(sse50_47['max_pulse_5m'],4.0,places=2)
        self.assertEqual(sse50_47['signal_label'],'MARKET_WIDE')
        gen_47 = s_47['generated_at']
        # 重复相同行情与收柱 -> 保持幂等不重复落库
        clock1.current = stamp('15:00:35')
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        self.assertEqual(store1.load_summary(DAY)['generated_at'],gen_47)
        # 同时间戳 15:00:03 对照组成交额修正 -> 内容变化自动升级
        tmp1b = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1b.cleanup)
        store1b = db.MonitorStore(tmp1b.name)
        store1b.init()
        store1b.save_base(self.bases,DAY)
        clock1b = FakeClock(stamp('15:00:05'))
        feed1b = FakeFeed()
        m1b = monitor.Monitor(15,store1b,feed=feed1b,clock=clock1b)
        bars_full = {c:{DAY:{slot:(8e7 if not POOL[c]['is_control'] else 6.375e7) for slot in a.SLOTS}} for c in POOL}
        q_rev1 = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_full[c][DAY].values()),
                         iopv_prem_pct=0.08,active_buy_pct=65.0,ob_imbalance_pct=30.0) for c in POOL}
        feed1b.history_data = bars_full
        feed1b.quotes_data = q_rev1
        with patch.object(m1b,'schedule_shares'):
            m1b.update(False)
        self.assertEqual(store1b.load_summary(DAY)['overview']['dominant_signal'],'LIKELY_BUY')
        clock1b.current = stamp('15:00:20')
        feed1b.quotes_data = {c:(dict(q_rev1[c],cum_amt=48*6.45e7) if POOL[c]['is_control'] else q_rev1[c]) for c in POOL}
        with patch.object(m1b,'schedule_shares'):
            m1b.update(False)
        self.assertEqual(store1b.load_summary(DAY)['overview']['dominant_signal'],'MARKET_WIDE')

        # 2. P1-19：47 柱断流期间更新基准(末窗基准 0.5e8 -> 1.0e8) -> 按新基准重算末窗脉冲为 2.0x/NORMAL，不残留旧 4x 脉冲
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        clock2 = FakeClock(stamp('15:00:05'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        d_p1,d_p2 = '2026-01-06','2026-01-05'
        feed2.history_data = {c:{d_p1:{slot:5e7 for slot in a.SLOTS},DAY:bars_47[c][DAY]} for c in POOL}
        feed2.quotes_data = q_same_ts
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertAlmostEqual(next(g for g in store2.load_summary(DAY)['indices'] if g['code']=='SSE50')['max_pulse_5m'],4.0,places=2)
        # 断流期间新增历史基准日 d_p2（末槽 1.5e8 -> 两日中位数 1.0e8 -> 新末窗脉冲 2e8/1e8 = 2.0x），仍仅 47 柱
        clock2.current = stamp('15:00:20')
        feed2.history_data = {c:{
            d_p2:{slot:(1.5e8 if slot==240 else 5e7) for slot in a.SLOTS},
            d_p1:{slot:5e7 for slot in a.SLOTS},
            DAY:bars_47[c][DAY],
        } for c in POOL}
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_re47 = store2.load_summary(DAY)
        sse50_re = next(g for g in s_re47['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(sse50_re['max_pulse_5m'],2.0,places=2)
        self.assertEqual(sse50_re['signal_label'],'NORMAL')
        self.assertEqual(sse50_re['anomaly_count'],0)

        # 3. P2-15：纯历史 48 柱终版(无正式收盘快照)收到非正式未来 15:00:50 行情 -> 不改写 quote_time 与 generated_at
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(stamp('15:00:10'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        bars_48 = {c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in POOL}
        feed3.history_data = bars_48
        feed3.quotes_data = {}
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        s_hist = store3.load_summary(DAY)
        self.assertEqual(s_hist['quote_time'],'15:00:00')
        clock3.current = stamp('15:00:46')
        feed3.quotes_data = {'510300':dict(ts=stamp('15:00:50'),price=4.0,cum_amt=48*5e7)}
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        s_after = store3.load_summary(DAY)
        self.assertEqual(s_after['quote_time'],'15:00:00')
        self.assertEqual(s_after['generated_at'],s_hist['generated_at'])

        # 4. P2-16：历史柱与 DB 正式快照同秒截至 14:55:00 且上证50当柱 4x -> 冷启动预览恢复 4x/MARKET_WIDE/1
        bars_same = {c:{slot:(2e8 if c in sse50_codes and slot==235 else 5e7) for slot in range(5,240,5)} for c in POOL}
        snaps_1455 = [dict(
            code=c,ts_hm='14:55:00',price=4.0,cum_amt=sum(bars_same[c].values()),
            cum_multiple=1.0,pulse_5m_multiple=(4.0 if c in sse50_codes else 1.0),
            iopv_prem_pct=0.0,direction_score=0.0,
        ) for c in POOL]
        h_r,h_g = a.analyze(monitor.historical_quotes(bars_same),self.bases,bars_same,235)
        p_same = sm.build_summary(DAY,h_r,h_g,self.bases,bars_same,snaps_1455,[],
                                  is_final=False,generated_at=DAY+' 14:55:10',quote_time='14:55:00')
        g_same = next(g for g in p_same['indices'] if g['code']=='SSE50')
        self.assertAlmostEqual(g_same['max_pulse_5m'],4.0,places=2)
        self.assertEqual(g_same['signal_label'],'MARKET_WIDE')
        self.assertEqual(g_same['anomaly_count'],len(sse50_codes))

        # 5. P2-17：12 只核心 10:00 曾全员 4x 脉冲，14:56 回落至 1x -> 盘中预览总览 dominant_signal 为 NORMAL（与宽基一致）且峰值保留 4x
        bars_all_peak = {c:{slot:(2e8 if not POOL[c]['is_control'] and slot==30 else 5e7) for slot in range(5,240,5)} for c in POOL}
        q_calm_all = {c:dict(cum_amt=sum(bars_all_peak[c].values())+1e7,minute=236,quote_time='14:56:00',
                             price=4.0,official=True,eligible=True,stale=False,iopv_prem_pct=0.0) for c in POOL}
        c_r,c_g = a.analyze(q_calm_all,self.bases,bars_all_peak,236)
        p_ov = sm.build_summary(DAY,c_r,c_g,self.bases,bars_all_peak,[],[],
                                is_final=False,generated_at=DAY+' 14:56:15',quote_time='14:56:00')
        self.assertAlmostEqual(p_ov['overview']['core_max_pulse_5m'],4.0,places=2)
        self.assertEqual(p_ov['overview']['dominant_signal'],'NORMAL')

    def test_round10_mixed_bars_partial_outage_core_pulse_and_preview_rebaseline(self):
        # 1. P1-20：沪深300混合 47/48 柱且断流期间末窗基准翻倍 -> 满 48 柱与 47 柱成员统一用新基准重算，宽基为 2.0x/NORMAL/0
        tmp1 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp1.cleanup)
        store1 = db.MonitorStore(tmp1.name)
        store1.init()
        clock1 = FakeClock(stamp('15:00:05'))
        feed1 = FakeFeed()
        m1 = monitor.Monitor(15,store1,feed=feed1,clock=clock1)
        csi300_codes = [c for c,info in POOL.items() if info['index']=='CSI300']
        d_p1,d_p2 = '2026-01-06','2026-01-05'
        bars_47 = {c:{slot:5e7 for slot in range(5,240,5)} for c in POOL}
        q_init = {c:dict(
            ts=stamp('15:00:03'),price=4.0,
            cum_amt=47*5e7+(2e8 if c in csi300_codes else 5e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        feed1.history_data = {c:{d_p1:{slot:5e7 for slot in a.SLOTS},DAY:bars_47[c]} for c in POOL}
        feed1.quotes_data = q_init
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        self.assertAlmostEqual(next(g for g in store1.load_summary(DAY)['indices'] if g['code']=='CSI300')['max_pulse_5m'],4.0,places=2)
        # 断流后新增 d_p2 使末窗基准翻倍至 1e8，同时 3 只补齐 48 柱、1 只仍 47 柱
        clock1.current = stamp('15:00:25')
        keep_47 = csi300_codes[-1]
        feed1.history_data = {c:{
            d_p2:{slot:(1.5e8 if slot==240 else 5e7) for slot in a.SLOTS},
            d_p1:{slot:5e7 for slot in a.SLOTS},
            DAY:(dict(bars_47[c]) if c==keep_47 else {**bars_47[c],240:(2e8 if c in csi300_codes else 5e7)}),
        } for c in POOL}
        feed1.quotes_data = {}
        with patch.object(m1,'schedule_shares'):
            m1.update(False)
        s_mix = store1.load_summary(DAY)
        g_mix = next(g for g in s_mix['indices'] if g['code']=='CSI300')
        self.assertAlmostEqual(g_mix['max_pulse_5m'],2.0,places=2)
        self.assertEqual(g_mix['signal_label'],'NORMAL')
        self.assertEqual(g_mix['anomaly_count'],0)

        # 2. P1-21：15:02 收到 12 核心 + 2 对照正式收盘(46 柱)落库后断流，再补齐第 47 柱 -> 允许升级并解锁 4x 脉冲
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:02:05'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        bars_46 = {c:{DAY:{slot:5e7 for slot in range(5,235,5)}} for c in POOL}
        bars_47_d = {c:{DAY:{**bars_46[c][DAY],235:5e7}} for c in POOL}
        two_ctrls = sm.CONTROL_CODES[:2]
        q_part_ctrl = {c:dict(
            ts=stamp('15:00:03'),price=4.0,
            cum_amt=47*5e7+(2e8 if c in csi300_codes else 5e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in list(sm.CORE_CODES)+list(two_ctrls)}
        feed2.history_data = bars_46
        feed2.quotes_data = q_part_ctrl
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        self.assertEqual(store2.load_summary(DAY)['completeness']['bars_slot_count'],12*46)
        clock2.current = stamp('15:02:20')
        feed2.history_data = bars_47_d
        feed2.quotes_data = {}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_up = store2.load_summary(DAY)
        self.assertEqual(s_up['completeness']['bars_slot_count'],12*47)
        self.assertAlmostEqual(next(g for g in s_up['indices'] if g['code']=='CSI300')['max_pulse_5m'],4.0,places=2)

        # 3. P1-22：12 核心前 47 柱均为 1x，正式收盘累计额推导末窗全员 4x -> 终版总览核心脉冲=4x 且 dominant_signal=MARKET_WIDE
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(stamp('15:00:05'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        q_all4 = {c:dict(
            ts=stamp('15:00:03'),price=4.0,
            cum_amt=47*5e7+(2e8 if not POOL[c]['is_control'] else 5e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        feed3.history_data = bars_47_d
        feed3.quotes_data = q_all4
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        s_core4 = store3.load_summary(DAY)
        self.assertAlmostEqual(s_core4['overview']['core_max_pulse_5m'],4.0,places=2)
        self.assertEqual(s_core4['overview']['dominant_signal'],'MARKET_WIDE')

        # 4. P2-15 遗留：纯历史 48 柱终版收到带盘口字段的非正式未来 15:00:50 行情 -> 盘口不得污染终版，也不得误落库
        tmp4 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp4.cleanup)
        store4 = db.MonitorStore(tmp4.name)
        store4.init()
        store4.save_base(self.bases,DAY)
        clock4 = FakeClock(stamp('15:00:10'))
        feed4 = FakeFeed()
        m4 = monitor.Monitor(15,store4,feed=feed4,clock=clock4)
        bars_48_d = {c:{DAY:{slot:5e7 for slot in a.SLOTS}} for c in POOL}
        feed4.history_data = bars_48_d
        feed4.quotes_data = {}
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        s_h0 = store4.load_summary(DAY)
        clock4.current = stamp('15:00:46')
        feed4.quotes_data = {'510300':dict(ts=stamp('15:00:50'),price=4.0,pct_chg=1.2,
                                           cum_amt=48*5e7,iopv_prem_pct=0.15,active_buy_pct=75.0)}
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        s_h1 = store4.load_summary(DAY)
        self.assertEqual(s_h1['generated_at'],s_h0['generated_at'])
        self.assertIsNone(s_h1['overview']['overall_iopv_prem_pct'])

        # 5. P2-18：14:56 上证50 4x 脉冲 -> 断流期间重建基准使末窗基准翻倍 -> 盘中预览信号与异动数更新为 NORMAL/0
        tmp5 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp5.cleanup)
        store5 = db.MonitorStore(tmp5.name)
        store5.init()
        clock5 = FakeClock(stamp('14:56:00'))
        feed5 = FakeFeed()
        m5 = monitor.Monitor(15,store5,feed=feed5,clock=clock5)
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        feed5.history_data = {c:{d_p1:{slot:5e7 for slot in a.SLOTS},DAY:bars_47[c]} for c in POOL}
        feed5.quotes_data = {c:dict(
            ts=stamp('14:56:00'),price=4.0,
            cum_amt=47*5e7+(4e7 if c in sse50_codes else 1e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        with patch.object(m5,'schedule_shares'):
            m5.update(False)
        # 断流期间通过 force=True 重建基准，末窗基准翻倍至 1e8 -> 当前脉冲降至 2.0x
        clock5.current = stamp('14:56:20')
        feed5.history_data = {c:{
            d_p2:{slot:(1.5e8 if slot==240 else 5e7) for slot in a.SLOTS},
            d_p1:{slot:5e7 for slot in a.SLOTS},
            DAY:bars_47[c],
        } for c in POOL}
        feed5.quotes_data = {}
        with patch.object(m5,'schedule_shares'):
            m5.update(True)
        prev_after = m5.get_summary(live=True)
        g_prev = next(g for g in prev_after['indices'] if g['code']=='SSE50')
        self.assertEqual(g_prev['signal_label'],'NORMAL')
        self.assertEqual(g_prev['anomaly_count'],0)

    def test_round11_slot240_direct_upsert_dir_post1502_future_pulse_and_zero_base(self):
        # 1. P1-23：510300 缺第 235 槽但已有第 240 槽(4x)，其余 11 只核心有前 47 柱+正式收盘(末窗 4x) -> 宽基与总览均为 4x/MARKET_WIDE
        bars_mix = {}
        for c in POOL:
            if c=='510300':
                bars_mix[c] = {slot:(2e8 if slot==240 else 5e7) for slot in a.SLOTS if slot!=235}
            else:
                bars_mix[c] = {slot:5e7 for slot in range(5,240,5)}
        q_mix = {c:dict(
            cum_amt=(47*5e7+(2e8 if not POOL[c]['is_control'] else 5e7)),
            minute=240,quote_time='15:00:03',price=4.0,official=True,eligible=True,stale=False,
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        r_m,g_m = a.analyze(q_mix,self.bases,bars_mix,240)
        s_m = sm.build_summary(DAY,r_m,g_m,self.bases,bars_mix,[],[],
                               is_final=True,generated_at=DAY+' 15:01:00',quote_time='15:00:03')
        csi300_m = next(g for g in s_m['indices'] if g['code']=='CSI300')
        self.assertAlmostEqual(csi300_m['max_pulse_5m'],4.0,places=2)
        self.assertEqual(csi300_m['signal_label'],'MARKET_WIDE')
        self.assertAlmostEqual(s_m['overview']['core_max_pulse_5m'],4.0,places=2)
        self.assertEqual(s_m['overview']['dominant_signal'],'MARKET_WIDE')

        # 2. P1-24：同秒先完整盘口(+24.5/LIKELY_BUY)再缺 IOPV 的残缺盘口 -> UPSERT 与总结均保留原方向分，不产生反向预警
        tmp2 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2.cleanup)
        store2 = db.MonitorStore(tmp2.name)
        store2.init()
        store2.save_base(self.bases,DAY)
        clock2 = FakeClock(stamp('15:00:05'))
        feed2 = FakeFeed()
        m2 = monitor.Monitor(15,store2,feed=feed2,clock=clock2)
        bars_all = {c:{DAY:{slot:(8e7 if not POOL[c]['is_control'] else 5e7) for slot in a.SLOTS}} for c in POOL}
        q_full = {c:dict(
            ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_all[c][DAY].values()),
            iopv_prem_pct=0.2,active_buy_pct=30.0,ob_imbalance_pct=30.0,
        ) for c in POOL}
        feed2.history_data = bars_all
        feed2.quotes_data = q_full
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_buy = store2.load_summary(DAY)
        self.assertEqual(s_buy['overview']['dominant_signal'],'LIKELY_BUY')
        self.assertGreater(s_buy['overview']['overall_direction_score'],20)
        # 同秒缺失 IOPV -> 保留原方向分与 LIKELY_BUY，且不写入反向 LIKELY_SELL 预警
        clock2.current = stamp('15:00:20')
        feed2.quotes_data = {c:dict(q_full[c],iopv_prem_pct=None) for c in POOL}
        with patch.object(m2,'schedule_shares'):
            m2.update(False)
        s_after = store2.load_summary(DAY)
        self.assertEqual(s_after['overview']['dominant_signal'],'LIKELY_BUY')
        self.assertGreater(s_after['overview']['overall_direction_score'],20)
        self.assertFalse(any(al['signal_label']=='LIKELY_SELL' for al in store2.alerts_for_date(DAY)))
        # P1-27：实时 /api/snapshot 的 ETF 与指数信号同样保持 LIKELY_BUY，不被同秒残缺盘口翻转
        self.assertTrue(all(g['signal_label']=='LIKELY_BUY' for g in m2.state.snapshot['indices']))
        self.assertTrue(all(r['signal_label']=='LIKELY_BUY' for r in m2.state.snapshot['etfs'] if not r['is_control']))

        # P1-26：成分行情错秒（3 只 15:00:03 + 1 只 15:00:04）且 15:00:03 成分同秒缺 IOPV 时，db.record 同样拦截反向指数预警
        tmp2b = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp2b.cleanup)
        store2b = db.MonitorStore(tmp2b.name)
        store2b.init()
        csi300_codes = [c for c,info in POOL.items() if info['index']=='CSI300']
        q_stagger_buy = {c:dict(
            cum_amt=sum(bars_all[c][DAY].values()),minute=240,
            quote_time=('15:00:04' if c==csi300_codes[-1] else '15:00:03'),
            price=4.0,official=True,eligible=True,stale=False,
            iopv_prem_pct=0.2,active_buy_pct=30.0,ob_imbalance_pct=30.0,
        ) for c in POOL}
        r_b1,g_b1 = a.analyze(q_stagger_buy,self.bases,{c:bars_all[c][DAY] for c in POOL},240)
        store2b.record(DAY,'15:00:04',r_b1,g_b1)
        q_stagger_drop = {c:(dict(q_stagger_buy[c],iopv_prem_pct=None) if c in csi300_codes[:3] else q_stagger_buy[c])
                          for c in POOL}
        r_b2,g_b2 = a.analyze(q_stagger_drop,self.bases,{c:bars_all[c][DAY] for c in POOL},240)
        store2b.record(DAY,'15:00:04',r_b2,g_b2)
        self.assertFalse(any(al['scope_key']=='CSI300' and al['signal_label']=='LIKELY_SELL'
                             for al in store2b.alerts_for_date(DAY)))

        # 3. P1-25：15:00:05 收到 12 核心 + 2 对照正式收盘(47 柱)后在 15:02 前断流 -> 15:02:15 及冷重启均能基于已持久化正式收盘首次归档
        tmp3 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp3.cleanup)
        store3 = db.MonitorStore(tmp3.name)
        store3.init()
        store3.save_base(self.bases,DAY)
        clock3 = FakeClock(stamp('15:00:05'))
        feed3 = FakeFeed()
        m3 = monitor.Monitor(15,store3,feed=feed3,clock=clock3)
        bars_47 = {c:{DAY:{slot:5e7 for slot in range(5,240,5)}} for c in POOL}
        q_14 = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48*5e7) for c in list(sm.CORE_CODES)+list(sm.CONTROL_CODES[:2])}
        feed3.history_data = bars_47
        feed3.quotes_data = q_14
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        self.assertIsNone(store3.load_summary(DAY))
        clock3.current = stamp('15:02:15')
        feed3.quotes_data = {}
        with patch.object(m3,'schedule_shares'):
            m3.update(False)
        s_1502 = store3.load_summary(DAY)
        self.assertIsNotNone(s_1502)
        self.assertEqual(s_1502['completeness']['status'],'limited')
        self.assertEqual(s_1502['completeness']['official_close_count'],12)

        # 4. P2-19：已有部分终版且 510050 缺正式快照(47 柱)，本机 15:02:15 收到其未来 15:02:50 9x 脉冲行情 -> 不得污染脉冲榜与落库
        tmp4 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp4.cleanup)
        store4 = db.MonitorStore(tmp4.name)
        store4.init()
        store4.save_base(self.bases,DAY)
        clock4 = FakeClock(stamp('15:02:05'))
        feed4 = FakeFeed()
        m4 = monitor.Monitor(15,store4,feed=feed4,clock=clock4)
        q_no_50 = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=48*5e7) for c in POOL if c!='510050'}
        feed4.history_data = bars_47
        feed4.quotes_data = q_no_50
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        s_p19_0 = store4.load_summary(DAY)
        self.assertIsNotNone(s_p19_0)
        clock4.current = stamp('15:02:15')
        feed4.quotes_data = {**q_no_50,'510050':dict(ts=stamp('15:02:50'),price=4.0,cum_amt=47*5e7+4.5e8)}
        with patch.object(m4,'schedule_shares'):
            m4.update(False)
        s_p19_1 = store4.load_summary(DAY)
        self.assertEqual(s_p19_1['generated_at'],s_p19_0['generated_at'])
        self.assertTrue(all(x['max_pulse_5m']<2.0 for x in s_p19_1['rankings']['top_pulse']))

        # 5. P2-20：14:56 上证50 4x 脉冲 -> 断流重建后末窗基准为 0 -> 宽基与峰值不残留旧 4x，预览恢复 NORMAL/0
        tmp5 = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp5.cleanup)
        store5 = db.MonitorStore(tmp5.name)
        store5.init()
        clock5 = FakeClock(stamp('14:56:00'))
        feed5 = FakeFeed()
        m5 = monitor.Monitor(15,store5,feed=feed5,clock=clock5)
        sse50_codes = [c for c,info in POOL.items() if info['index']=='SSE50']
        d_p1 = '2026-01-06'
        feed5.history_data = {c:{d_p1:{slot:5e7 for slot in a.SLOTS},DAY:bars_47[c][DAY]} for c in POOL}
        feed5.quotes_data = {c:dict(
            ts=stamp('14:56:00'),price=4.0,
            cum_amt=47*5e7+(4e7 if c in sse50_codes else 1e7),
            iopv_prem_pct=0.0,active_buy_pct=50.0,
        ) for c in POOL}
        with patch.object(m5,'schedule_shares'):
            m5.update(False)
        clock5.current = stamp('14:56:20')
        # 断流重建基准，末槽基准为 0 -> 末窗脉冲变为不可计算
        feed5.history_data = {c:{
            d_p1:{slot:(0.0 if slot==240 else 5e7) for slot in a.SLOTS},
            DAY:bars_47[c][DAY],
        } for c in POOL}
        feed5.quotes_data = {}
        with patch.object(m5,'schedule_shares'):
            m5.update(True)
        prev_z = m5.get_summary(live=True)
        g_z = next(g for g in prev_z['indices'] if g['code']=='SSE50')
        self.assertEqual(g_z['signal_label'],'NORMAL')
        self.assertEqual(g_z['anomaly_count'],0)
        self.assertLess(g_z['max_pulse_5m'],2.0)

        # P2-21：14:55 第 235 槽已收柱且重建后该槽基准归零 -> 冷启动预览绝不回退旧 4x 快照脉冲
        bars_235 = {c:{slot:(2e8 if c in sse50_codes and slot==235 else 5e7) for slot in range(5,240,5)} for c in POOL}
        snaps_235 = [dict(
            code=c,ts_hm='14:55:00',price=4.0,cum_amt=sum(bars_235[c].values()),
            cum_multiple=1.0,pulse_5m_multiple=(4.0 if c in sse50_codes else 1.0),
            iopv_prem_pct=0.0,direction_score=0.0,
        ) for c in POOL]
        zero_235_bases = {c:a.baseline({d_p1:{slot:(0.0 if slot==235 else 5e7) for slot in a.SLOTS}},DAY) for c in POOL}
        hz_r,hz_g = a.analyze(monitor.historical_quotes(bars_235),zero_235_bases,bars_235,235)
        prev_z235 = sm.build_summary(DAY,hz_r,hz_g,zero_235_bases,bars_235,snaps_235,[],
                                     is_final=False,generated_at=DAY+' 14:55:15',quote_time='14:55:00')
        g_z235 = next(g for g in prev_z235['indices'] if g['code']=='SSE50')
        self.assertEqual(g_z235['signal_label'],'NORMAL')
        self.assertEqual(g_z235['anomaly_count'],0)
        self.assertTrue(all(x['max_pulse_5m']<2.0 for x in prev_z235['rankings']['top_pulse']))


if __name__=='__main__':
    unittest.main()
