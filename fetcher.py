import json
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.request import Request, urlopen

from analyzer import SLOTS, clock, minute, phase, slot_end, valid_amount
from config import POOL, TZ

UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
SECIDS = {c: ('1.' if i['exchange'] == 'SSE' else '0.') + c for c, i in POOL.items()}
SYMBOLS = [('sh' if s.startswith('1') else 'sz') + c for c, s in SECIDS.items()]
SLOT_BY_TIME = {clock(m): m for m in SLOTS}


def num(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def usable(q):
    return bool(q.get('ts') and (q.get('price') or 0) > 0 and (q.get('cum_amt') or 0) > 0)


def compatible(a, b):
    def window(ts):
        return ts.date(), phase(ts), slot_end(minute(ts.strftime('%H:%M:%S')))
    return abs((a - b).total_seconds()) <= 15 and window(a) == window(b)


def parse_bars(lines, requested_at):
    # 以请求开始时间为界，即使响应跨过槽尾也不接纳未完成柱。
    days = {}
    for line in lines:
        if not isinstance(line, str):
            continue
        fields = line.split(',')
        if len(fields) < 9:
            continue
        try:
            end = datetime.strptime(fields[0], '%Y-%m-%d %H:%M').replace(tzinfo=TZ)
        except ValueError:
            continue
        slot = SLOT_BY_TIME.get(fields[0][11:])
        value = num(fields[6])
        if (slot and end < requested_at and end.weekday() < 5 and valid_amount(value)
                and end.strftime('%Y-%m-%d %H:%M') == fields[0]):
            days.setdefault(fields[0][:10], {})[slot] = value
    return days


def parse_east_quotes(diff):
    result = {}
    for x in diff:
        if not isinstance(x, dict) or not isinstance(x.get('f12'), str) or x['f12'] not in POOL:
            continue
        stamp = num(x.get('f124'))
        if not stamp or stamp < 0:
            continue
        try:
            ts = datetime.fromtimestamp(stamp, TZ)
        except (OSError, OverflowError, ValueError):
            continue
        q = {k: num(x.get('f' + str(i))) for i, k in [
            (2, 'price'), (3, 'pct_chg'), (6, 'cum_amt'), (15, 'high'),
            (16, 'low'), (17, 'open'), (18, 'prev_close'), (441, 'iopv'),
        ]}
        if (q['iopv'] or 0) <= 0:
            q['iopv'] = None
        result[x['f12']] = dict(q, ts=ts)
    return result


def parse_tencent_quotes(raw):
    result = {}
    for line in raw.split(';'):
        a = line.split('~')
        if len(a) < 36 or a[2] not in POOL:
            continue
        try:
            ts = datetime.strptime(a[30], '%Y%m%d%H%M%S').replace(tzinfo=TZ)
        except ValueError:
            continue
        def percent(x, y):
            return 100 * x / y if y > 0 else None
        buy, sell = num(a[7]), num(a[8])
        levels = [num(a[i]) for i in range(10, 29, 2)]
        bid, ask = (sum(levels[:5]), sum(levels[5:])) if None not in levels else (0, 0)
        parts = a[35].split('/')
        result[a[2]] = dict(
            ts=ts, price=num(a[3]), prev_close=num(a[4]), open=num(a[5]),
            pct_chg=num(a[32]), high=num(a[33]), low=num(a[34]),
            cum_amt=num(parts[2]) if len(parts) > 2 else None,
            active_buy_pct=percent(buy, buy + sell) if None not in (buy, sell) else None,
            ob_imbalance_pct=percent(bid - ask, bid + ask),
        )
    return result


def merge_quotes(em, qq):
    quotes = {}
    health = dict(eastmoney=0, tencent=0)
    for c in POOL:
        a, b = em.get(c, {}), qq.get(c, {})
        if a and b and not compatible(a['ts'], b['ts']):
            candidates = [x for x in (a, b) if usable(x)]
            if not candidates:
                continue
            newest = max(candidates, key=lambda x: x['ts'])
            a, b = (a, {}) if newest is a else ({}, b)
        q = {**b, **{k: v for k, v in a.items() if v is not None}}
        for key in ('price', 'cum_amt'):
            if (q.get(key) or 0) <= 0:
                q[key] = b.get(key)
        if not usable(q):
            continue
        owner = a if (a.get('cum_amt') or 0) > 0 else b
        q['ts'] = owner['ts']
        q['source'] = '东财' if owner is a else '腾讯'
        nav = q.get('iopv')
        q['iopv_prem_pct'] = (q['price'] / nav - 1) * 100 if nav and nav > 0 else None
        quotes[c] = q
        health['eastmoney'] += int(usable(a))
        health['tencent'] += int(usable(b))
    return quotes, health


class LiveMarketFeed:
    def __init__(self, *, http_get=None, stop_event=None):
        self.stop_event = stop_event or threading.Event()
        self._http_get = http_get

    def stop(self):
        self.stop_event.set()

    def request(self, url, referer='https://quote.eastmoney.com/', encoding='utf-8'):
        if self.stop_event.is_set():
            raise InterruptedError
        if self._http_get is not None:
            return self._http_get(url, referer, encoding)
        req = Request(url, headers={'User-Agent': UA, 'Referer': referer, 'Connection': 'close'})
        with urlopen(req, timeout=6) as response:
            return response.read().decode(encoding)

    def east(self, path, history=False):
        host = 'push2his' if history else 'push2'
        for attempt in range(5):
            try:
                prefix = ['', '80.', '', '82.', ''][attempt]
                data = json.loads(self.request(f'https://{prefix}{host}.eastmoney.com/api/qt/{path}'))['data']
                if data:
                    return data
            except (OSError, ValueError, KeyError, TypeError, EOFError):
                pass
            if self.stop_event.wait(.18 * (attempt + 1)):
                raise InterruptedError
        raise ValueError('东财未返回有效数据')

    def history(self, code, short=False):
        path = ('stock/kline/get?fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59'
                f'&klt=5&fqt=0&secid={SECIDS[code]}')
        days = {}

        def append(limit, end):
            started = datetime.now(TZ)
            lines = self.east(f'{path}&lmt={limit}&end={end}', True)['klines']
            for date, values in parse_bars(lines, started).items():
                days.setdefault(date, {}).update(values)

        append(60 if short else 1000, '20500101')
        if short or not days:
            return days
        if sum(len(v) == 48 for d, v in days.items() if d < max(days)) < 20:
            try:
                append(100, min(days).replace('-', ''))
            except Exception:
                logging.warning('%s 历史补拉失败', code)
        return days

    def _safe(self, fn, *args):
        try:
            return fn(*args)
        except Exception as exc:
            logging.warning('%s %s %s', fn.__name__, args, type(exc).__name__)
            return {}

    def histories(self, codes, short=False):
        with ThreadPoolExecutor(5) as pool:
            return dict(zip(codes, pool.map(lambda c: self._safe(self.history, c, short), codes)))

    def east_quotes(self):
        path = 'ulist.np/get?fltt=2&fields=f2,f3,f4,f5,f6,f12,f14,f15,f16,f17,f18,f124,f441&secids='
        return parse_east_quotes(self.east(path + ','.join(SECIDS.values()))['diff'])

    def tencent_quotes(self):
        raw = self.request('https://qt.gtimg.cn/q=' + ','.join(SYMBOLS), 'https://gu.qq.com/', 'gbk')
        return parse_tencent_quotes(raw)

    def realtime(self):
        with ThreadPoolExecutor(2) as pool:
            e = pool.submit(self._safe, self.east_quotes)
            t = pool.submit(self._safe, self.tencent_quotes)
            em, qq = e.result(), t.result()
        return merge_quotes(em, qq)

    def shares(self, today):
        dates = []
        by_code = {}
        for n in range(1, 13):
            if self.stop_event.is_set():
                return []
            day = today - timedelta(days=n)
            if day.weekday() >= 5:
                continue
            url = ('https://query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L'
                   f'&STAT_DATE={day}&pageHelp.pageSize=1000')
            try:
                payload = json.loads(self.request(url, 'https://www.sse.com.cn/'))
                rows = payload.get('result')
                if rows is None:
                    rows = (payload.get('pageHelp') or {}).get('data')
                if not isinstance(rows, list):
                    return []
            except (OSError, ValueError, TypeError, AttributeError):
                # 请求失败不能当成休市跳过，否则两期可能不相邻。
                return []
            if not rows:
                continue
            date = day.isoformat()
            dates.append(date)
            for r in rows:
                if not isinstance(r, dict) or r.get('STAT_DATE') != date:
                    continue
                c = r.get('SEC_CODE')
                if not isinstance(c, str) or c not in POOL or POOL[c]['is_control'] or POOL[c]['exchange'] != 'SSE':
                    continue
                value = num(str(r.get('TOT_VOL')).replace(',', ''))
                if value is not None and 0 <= value < 9e14:
                    by_code.setdefault(c, {})[date] = round(value * 10000)
            if len(dates) == 2:
                new, old = dates
                return [dict(trade_date=new, previous_date=old, code=c, shares=v[new], delta_shares=v[new] - v[old])
                        for c, v in by_code.items() if new in v and old in v]
        return []
