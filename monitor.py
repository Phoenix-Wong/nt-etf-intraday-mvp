import logging
import math
import threading
import time
from datetime import datetime
from typing import NamedTuple

import analyzer as a
from config import POOL, TZ
from fetcher import LiveMarketFeed
import summary as sm


class MonitorState(NamedTuple):
    snapshot: dict
    bases: dict
    bars: dict
    minute: float


class SystemClock:
    def now(self):
        return datetime.now(TZ)

    def monotonic(self):
        return time.monotonic()


def curve(target, state, store):
    snap, bases, bars, t = state
    rows = [r for r in snap['etfs'] if r['code'] == target or
            (not r['is_control'] and target == 'index:' + r['index'])]
    if not rows:
        raise ValueError
    codes = [r['code'] for r in rows]
    t = max((r.get('minute', t) for r in rows if r.get('cum_amt') is not None), default=t)
    quote_time = max((r.get('quote_time', '') for r in rows), default='') or snap['quote_time']
    observed = {}
    for r in store.premiums(snap['trade_date']):
        if r['code'] in codes:
            m = a.minute(r['ts_hm'])
            observed.setdefault(a.slot_end(m), {})[r['code']] = r
    points = []
    cumulative = 0
    for slot in [0, *a.SLOTS]:
        live = slot > 0 and slot - 5 < t <= slot
        mm = t if live else slot
        ref = a.total(a.interpolate(bases.get(c), mm) for c in codes)
        bar_ref = a.total(bases[c][slot].bar if bases.get(c) else None for c in codes) if slot else 0
        delta = prem = None
        amt = 0 if not slot else None
        if live:
            amt = a.total(r['cum_amt'] for r in rows)
            if all('base_cum_amt' in r for r in rows):
                ref = a.total(r['base_cum_amt'] for r in rows)
            delta = amt - cumulative if None not in (amt, cumulative) and amt >= cumulative else None
            prem = a.weighted(rows, 'iopv_prem_pct')
        elif 0 < slot <= t:
            delta = a.total(bars.get(c, {}).get(slot) for c in codes)
            cumulative = amt = a.total([cumulative, delta])
        cutoff_slot = a.slot_end(t) if t else 0
        if prem is None and slot <= cutoff_slot:
            prem = a.weighted(observed.get(slot, {}).values(), 'iopv_prem_pct')
        points.append(dict(
            slot_mm=slot, minute=mm, time=quote_time if live else a.clock(slot),
            base_cum_amt=ref, cum_amt=amt, cum_multiple=a.ratio(amt, ref),
            bar_amt=delta, median_bar_amt=bar_ref, iopv_prem_pct=prem,
        ))
        if live and mm < slot:
            points.append(dict(
                slot_mm=slot, minute=slot, time=a.clock(slot),
                base_cum_amt=a.total(a.interpolate(bases.get(c), slot) for c in codes),
                cum_amt=None, cum_multiple=None, bar_amt=None, median_bar_amt=bar_ref, iopv_prem_pct=None,
            ))
    return dict(target=target, trade_date=snap['trade_date'], points=points)


def prepare_quotes(quotes, latest, dt):
    prepared = {}
    for c, raw in quotes.items():
        q = raw.copy()
        ts = q.pop('ts')
        if ts.date() != latest.date():
            continue
        hm = ts.strftime('%H:%M:%S')
        stale = a.is_quote_stale(ts, latest, dt)
        official = not stale and a.official(ts, dt)
        prepared[c] = dict(
            q, quote_time=hm, minute=0 if hm < '09:30:00' else a.minute(hm),
            stale=stale, official=official, eligible=official,
        )
    return prepared


def historical_quotes(bars):
    quotes = {}
    for c, values in bars.items():
        last = 0
        for slot in a.SLOTS:
            if slot not in values:
                break
            last = slot
        if last:
            quotes[c] = dict(
                cum_amt=sum(values[k] for k in range(5, last + 1, 5)), source='历史K线',
                minute=last, quote_time=a.clock(last) + ':00', eligible=False, official=False,
            )
    return quotes


def share_summary(items):
    if items:
        return dict(
            trade_date=items[0]['trade_date'], previous_date=items[0].get('previous_date'),
            count=len(items), items=items, delta_shares=sum(i['delta_shares'] for i in items),
        )


class Monitor:
    def __init__(self, interval, store, *, feed=None, clock=None, summaries=None):
        self.interval = interval
        self.store = store
        self.feed = feed or LiveMarketFeed()
        self.clock = clock or SystemClock()
        self.summaries = summaries or sm.SummaryManager(store)
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.stop_event = threading.Event()
        self.force = self.rebuilding = False
        self.last = self.last_rebuild = -math.inf
        self.t1 = share_summary(self.store.latest_shares())
        self.t1_status = 'pending'
        self.t1_thread = None
        self.retry_at = 0
        self.check_day = None
        self.history = self.store.load_closed_bars(max_days=24, cutoff=self.clock.now())
        self.has_realtime_snapshot = False
        rows, groups = a.analyze({}, {}, {}, 240)
        self.state = MonitorState(
            dict(
                updated_at=None, trade_date='', quote_time='', market_status='加载中',
                interval=interval, baseline_days=0, data_sources_health={},
                indices=groups, etfs=rows, alerts=self.store.alerts(), stale=True,
            ),
            {}, {}, 240,
        )
        self.last_slot = None
        self.last_post_close_retry = None
        self.missing = set()

    def stop(self):
        self.stop_event.set()
        self.feed.stop()
        self.event.set()

    def snapshot_payload(self):
        return dict(
            self.state.snapshot,
            t1_summary=self.t1,
            t1_status=self.t1_status,
            latest_summary=self.summaries.latest_meta(),
            thresholds=dict(
                cum=a.CUM_THRESHOLD, pulse=a.PULSE_THRESHOLD,
                spread=a.SPREAD_THRESHOLD, score=a.SCORE_THRESHOLD,
            ),
        )

    def curve_payload(self, target):
        return curve(target, self.state, self.store)

    def list_summaries(self, limit=30):
        return self.summaries.list_recent(limit)

    def get_summary(self, date=None, *, live=False):
        return self.summaries.get(date, live=live, state=self.state, dt=self.clock.now())

    def generate_summary(self):
        return self.summaries.generate(lambda: self.state, self.clock.now())

    def trigger(self, force=False):
        with self.lock:
            stamp = self.clock.monotonic()
            if force:
                if self.force or self.rebuilding or stamp - self.last_rebuild < 15:
                    return False
                self.last_rebuild = stamp
                self.force = True
            elif stamp - self.last < 3:
                return False
            else:
                self.last = stamp
            self.event.set()
            return True

    def run(self):
        while not self.stop_event.is_set():
            with self.lock:
                self.rebuilding, self.force = self.force, False
                self.event.clear()
            try:
                self.update(self.rebuilding)
            except InterruptedError:
                if self.stop_event.is_set():
                    break
            except Exception:
                logging.exception('刷新失败')
                st = self.state
                self.state = MonitorState(dict(st.snapshot, stale=True, market_status='刷新失败'),
                                          st.bases, st.bars, st.minute)
            finally:
                with self.lock:
                    self.rebuilding = False
            if not self.stop_event.is_set():
                self.event.wait(self.interval)

    def schedule_shares(self, day, quotes):
        if self.stop_event.is_set() or (self.t1_thread and self.t1_thread.is_alive()):
            return
        if self.check_day == day and (self.t1_status == 'ok' or self.clock.monotonic() < self.retry_at):
            return
        self.check_day = day
        self.t1_status = 'pending'
        self.t1_thread = threading.Thread(target=self.check_shares, args=(day, quotes), daemon=True)
        self.t1_thread.start()

    def check_shares(self, day, quotes):
        try:
            items = self.feed.shares(day)
            if items and not self.stop_event.is_set():
                for item in items:
                    price = quotes.get(item['code'], {}).get('prev_close')
                    item['est_flow_yi'] = item['delta_shares'] * price / 1e8 if price else None
                now_dt = self.clock.now()
                self.store.save_shares(items, now_dt.isoformat())
                self.t1 = share_summary(items)
                self.t1_status = 'ok'
                self.summaries.backfill_t1(items[0].get('trade_date'), now_dt.strftime('%Y-%m-%d %H:%M:%S'))
                return
        except Exception:
            logging.exception('份额复核失败')
        self.retry_at = self.clock.monotonic() + 300
        self.t1_status = 'failed_retry'

    def _refresh_bases(self, date, force=False):
        if not date:
            return self.state.bases
        bases = {c: b for c, b in self.store.load_base(date).items() if len(b) == 48}
        for c, days in self.history.items():
            base = a.baseline(days, date)
            if base and (force or not bases.get(c) or base[5].days >= bases[c][5].days):
                bases[c] = base
        self.store.save_base(bases, date)
        return bases

    def _mark_missing_bars(self, dt, latest, quotes, bars):
        if a.phase(dt) == 'close':
            if dt.strftime('%H:%M') < '15:20':
                today = dt.date().isoformat()
                for c in POOL:
                    day_bars = self.history.get(c, {}).get(today, {})
                    if any(k not in day_bars for k in a.SLOTS):
                        self.missing.add(c)
            return
        if latest:
            for c, q in quotes.items():
                end = a.slot_end(q['minute']) if q['minute'] else 0
                if any(k not in bars.get(c, {}) for k in range(5, end, 5)):
                    self.missing.add(c)

    def update(self, force=False):
        dt = self.clock.now()
        today = dt.date().isoformat()
        hm_now = dt.strftime('%H:%M')
        key = (dt.date(), int(a.minute(hm_now) // 5), a.market_status(dt))
        post_close_slow = a.phase(dt) == 'close' and hm_now >= '15:20'
        post_close_bucket = (dt.date(), dt.hour * 12 + dt.minute // 5)
        if force or key != self.last_slot:
            codes = list(POOL)
        elif post_close_slow:
            # 15:20 后将缺柱补拉与当日历史探测统一收敛到 5 分钟低频桶（至 18:00），防止 15s 连续刷接口。
            if hm_now < '18:00' and post_close_bucket != self.last_post_close_retry:
                codes = sorted(set(self.missing) | {c for c in POOL if len(self.history.get(c, {}).get(today, {})) < 48})
            else:
                codes = []
        else:
            codes = list(self.missing)
        if codes:
            short = not force and self.last_slot and self.last_slot[0] == dt.date() and all(
                self.state.bases.get(c) and self.state.bases[c][5].days == 20 for c in codes)
            fresh = self.feed.histories(codes, bool(short))
            if self.stop_event.is_set():
                return
            self.missing = {c for c in codes if not fresh.get(c)}
            saved = self.store.save_closed_bars(fresh, cutoff=dt)
            for c, days in saved.items():
                cached = self.history.setdefault(c, {})
                for day, values in days.items():
                    cached.setdefault(day, {}).update(values)
                self.history[c] = dict(sorted(cached.items())[-24:])
            self.last_slot = key
            if post_close_slow:
                self.last_post_close_retry = post_close_bucket
        quotes, health = self.feed.realtime()
        dt = self.clock.now()
        if self.stop_event.is_set():
            return
        self.schedule_shares(dt.date(), quotes)
        latest = max((q['ts'] for q in quotes.values()), default=None)
        hist_date = max((d for v in self.history.values() for d in v), default='')
        quote_date = latest.date().isoformat() if latest else ''
        # 实时源返回过期前一日行情但历史源已推进到新交易日时，让新交易日历史接管而不是继续被旧日掩盖。
        if latest and hist_date and hist_date > quote_date:
            latest = None
            quotes = {}
        health.update(history=len(POOL) - len(self.missing),
                      iopv=sum(bool(q.get('iopv')) for q in quotes.values()))
        st = self.state
        st_date = st.snapshot.get('trade_date') or ''
        # 仅当历史数据尚未推进到新交易日时保留同日旧实时快照；跨交易日断流切回新交易日历史路径以持续补柱并自动归档。
        if not latest and self.has_realtime_snapshot and (not hist_date or hist_date <= st_date):
            date = st_date
            bars = {c: days.get(date, {}).copy() for c, days in self.history.items()} if date else st.bars
            bases = self._refresh_bases(date, force) if codes and date else st.bases
            self._mark_missing_bars(dt, None, {}, bars)
            self.state = MonitorState(
                dict(st.snapshot, stale=True, data_sources_health=health, market_status='行情中断'),
                bases, bars, st.minute,
            )
            if date and a.phase(dt) == 'close':
                self.summaries.maybe_record_close(
                    date, dt, latest=None, stale=True,
                    rows=st.snapshot.get('etfs') or [], groups=st.snapshot.get('indices') or [],
                    bases=bases, bars=bars, quote_time=st.snapshot.get('quote_time', ''), force=force,
                )
            return
        date = latest.date().isoformat() if latest else hist_date
        # 发布的字典独立于下一轮会原地更新的缓存。
        bars = {c: days.get(date, {}).copy() for c, days in self.history.items()}
        quotes = prepare_quotes(quotes, latest, dt) if latest else historical_quotes(bars)
        if not quotes:
            self._mark_missing_bars(dt, None, {}, bars)
            bases = self._refresh_bases(date, force) if (codes or date != st_date) and date else st.bases
            self.state = MonitorState(
                dict(st.snapshot, market_status='数据不可用', data_sources_health=health),
                bases, {}, 240,
            )
            return
        hm = max(q['quote_time'] for q in quotes.values())
        t = max(q['minute'] for q in quotes.values())
        self._mark_missing_bars(dt, latest, quotes, bars)
        if codes or date != st_date:
            bases = self._refresh_bases(date, force)
        else:
            bases = st.bases
        # 同秒重复行情若缺失部分盘口字段，先从同日上一轮同秒已确认行情补齐，保证实时看板、预警与落库一致。
        if latest and st_date == date:
            prev_rows = {r['code']: r for r in (st.snapshot.get('etfs') or []) if r.get('official') and not r.get('stale')}
            for code, q in quotes.items():
                prev = prev_rows.get(code)
                if prev and prev.get('quote_time') == q.get('quote_time'):
                    for k in ('iopv', 'iopv_prem_pct', 'active_buy_pct', 'ob_imbalance_pct'):
                        if q.get(k) is None and prev.get(k) is not None:
                            q[k] = prev[k]
        rows, groups = a.analyze(quotes, bases, bars, t)
        stale = a.is_snapshot_stale(latest, dt)
        for group in groups:
            group['official'] = group['eligible']
        if latest and any(r.get('official') for r in rows):
            self.store.record(date, hm, rows, groups)
        snap = dict(
            updated_at=dt.strftime('%Y-%m-%d %H:%M:%S'), market_status=a.market_status(dt),
            quote_time=hm, trade_date=date, interval=self.interval, stale=stale,
            baseline_days=min(r['sample_days'] for r in rows), data_sources_health=health,
            indices=groups, etfs=rows, alerts=self.store.alerts(),
        )
        # 先发布新状态再写入收盘总结，消除并发 generate_summary() 读到旧快照的窗口。
        self.state = MonitorState(snap, bases, bars, t)
        self.has_realtime_snapshot = bool(latest)
        self.summaries.maybe_record_close(
            date, dt, latest=latest, stale=stale, rows=rows, groups=groups,
            bases=bases, bars=bars, quote_time=hm, force=force,
        )
        logging.info('行情 %s %s 来源 %s 基准 %s 日', date, hm, health, snap['baseline_days'])
