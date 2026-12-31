import math
from statistics import median
from typing import NamedTuple

from config import (CONTROLS, CUM_THRESHOLD, INDICES, POOL, PULSE_THRESHOLD,
                    SCORE_THRESHOLD, SPREAD_THRESHOLD)

SLOTS = range(5, 241, 5)
LABELS = dict(NORMAL='常规波动', MARKET_WIDE='全市场普放量', HIGH_CHURN='放量分歧，待复核',
              LIKELY_BUY='疑似托底增持', LIKELY_SELL='疑似控市减持', UNKNOWN='数据不足',
              CONTROL='对照组')
PHASE_STATUS = dict(weekend='已收盘', close='已收盘', auction='盘前',
                    **{'break': '午休', 'continuous': '交易中'})
ALERTS = {'HIGH_CHURN','LIKELY_BUY','LIKELY_SELL'}


class BaselineSlot(NamedTuple):
    cum: float
    bar: float
    days: int


def finite_num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def minute(hm):
    h, m, *s = map(int, hm.split(':'))
    t = h*60 + m + (s[0]/60 if s else 0)
    return max(1, min(120, t-570) + max(0, min(120, t-780)))


def slot_end(t):
    return min(240, max(5, math.ceil(t/5)*5))


def clock(mm):
    t = round(mm) + (570 if mm <= 120 else 660)
    return f'{t//60:02}:{t%60:02}'


def valid_amount(value):
    return type(value) in (float, int) and 0 <= value <= 1e100 and math.isfinite(value)


def phase(ts):
    hm = ts.strftime('%H:%M:%S')
    if ts.weekday() >= 5:
        return 'weekend'
    if hm < '09:30:00':
        return 'auction'
    if '11:30:00' < hm < '13:00:00':
        return 'break'
    return 'close' if hm >= '15:00:00' else 'continuous'


def market_status(dt):
    return PHASE_STATUS[phase(dt)]


def is_quote_stale(ts, latest, now):
    return ((latest - ts).total_seconds() > 90
            or (phase(now) == 'continuous' and (now - ts).total_seconds() > 90))


def is_snapshot_stale(latest, now):
    if not latest:
        return True
    return (now.date() != latest.date()
            or (phase(now) == 'continuous' and (now - latest).total_seconds() > 90)
            or (phase(now) == 'close' and phase(latest) != 'close'))


def official(ts, now):
    if ts.date() != now.date() or ts > now:
        return False
    if phase(ts) == 'close':
        return phase(now) == 'close'
    return (phase(ts) == phase(now) == 'continuous'
            and (now-ts).total_seconds() <= 90)


def baseline(days, date):
    complete = sorted(d for d in days if d < date and all(valid_amount(days[d].get(k)) for k in SLOTS))[-20:]
    if not complete:
        return {}
    totals = [0]*len(complete)
    result = {}
    for slot in SLOTS:
        bars = [days[d][slot] for d in complete]
        totals = [a+b for a,b in zip(totals,bars)]
        result[slot] = BaselineSlot(median(totals), median(bars), len(complete))
    return result


def interpolate(base, t):
    if not base:
        return None
    t = max(0, min(240, t))
    left = min(235, int(t//5)*5)
    a = base[left].cum if left else 0
    return a + (base[left+5].cum-a)*(t-left)/5


def ratio(a,b):
    return a/b if a is not None and b and b > 0 else None


def open_slot_delta(amount, bars, base, t):
    if amount is None or t is None or t <= 0:
        return None
    end = slot_end(t)
    start = end - 5
    if end not in base or any(not valid_amount(bars.get(k)) for k in range(5, end, 5)):
        return None
    delta = amount - sum(bars[k] for k in range(5, end, 5))
    scaled_ref = base[end].bar * (t - start) / 5
    if delta < 0 or scaled_ref <= 0:
        return None
    return end, delta, scaled_ref


def pulse(amount, bars, base, t):
    live = open_slot_delta(amount, bars, base, t)
    return ratio(live[1], live[2]) if live else None


def spread(group, multiple, controls):
    valid = [v for v in controls.values() if v is not None and v > 0]
    ref = controls.get(CONTROLS[group]) if group in CONTROLS else (median(valid) if valid else None)
    return ratio(multiple, ref)


def clip(x):
    return max(-100,min(100,x))


def direction_score(q):
    factors = []
    for key, weight, center, scale in [('iopv_prem_pct',40,0,500), ('active_buy_pct',25,50,4),
                                        ('ob_imbalance_pct',15,0,1)]:
        if q.get(key) is not None:
            factors.append((weight,clip((q[key]-center)*scale)))
    p,h,l,o,c = (q.get(k) for k in ('price','high','low','open','pct_chg'))
    if p and h and l and o and h > l and c is not None:
        pos = (p-l)/(h-l)
        scene = (pos-.5)*100 + clip((p/o-1)*10000)*.3
        scene += 20 if c < 0 and pos > .5 else -20 if c > 0 and pos < .5 else 0
        factors.append((20,clip(scene)))
    return ratio(sum(w*s for w,s in factors),sum(w for w,s in factors))


def abnormal(m,p):
    return (m or 0) >= CUM_THRESHOLD or (p or 0) >= PULSE_THRESHOLD


def classify(m,p,gap,score):
    if m is None:
        return 'UNKNOWN'
    if not abnormal(m,p):
        return 'NORMAL'
    if gap is None:
        return 'UNKNOWN'
    if gap < SPREAD_THRESHOLD:
        return 'MARKET_WIDE'
    if score is None:
        return 'UNKNOWN'
    return 'LIKELY_BUY' if score >= SCORE_THRESHOLD else 'LIKELY_SELL' if score <= -SCORE_THRESHOLD else 'HIGH_CHURN'


def weighted(rows,key):
    items = [(r['cum_amt'],r[key]) for r in rows if r[key] is not None and r['cum_amt']]
    return ratio(sum(w*x for w,x in items),sum(w for w,x in items))


def total(values):
    values = list(values)
    return None if None in values else sum(values)


def analyze(quotes,bases,bars,t):
    rows = []
    for code,info in POOL.items():
        q = quotes.get(code,{})
        base = bases.get(code,{})
        amt = q.get('cum_amt')
        mm = q.get('minute',t)
        ref = interpolate(base,mm) if mm else None
        eligible = not q.get('stale') and q.get('eligible', True)
        r = dict.fromkeys(['price','pct_chg','iopv','iopv_prem_pct','active_buy_pct','ob_imbalance_pct'])
        r.update(info)
        r.update(q)
        r.update(minute=mm,slot_mm=slot_end(mm) if mm else 0,eligible=eligible,cum_amt=amt,base_cum_amt=ref,cum_multiple=ratio(amt,ref),
                 pulse_5m_multiple=pulse(amt,bars.get(code,{}),base,mm) if eligible and mm and amt is not None else None,
                 direction_score=direction_score(q) if eligible else None,sample_days=base[5].days if base else 0,
                 order_book_imbalance_pct=q.get('ob_imbalance_pct'))
        rows.append(r)
    controls = {r['code']:r['cum_multiple'] for r in rows if r['is_control'] and r['eligible']}
    groups = []
    for key,name in INDICES.items():
        members = [r for r in rows if r['index']==key and not r['is_control']]
        amt,ref = (total(r[k] for r in members) for k in ('cum_amt','base_cum_amt'))
        valid = [r for r in members if r['eligible'] and r['cum_amt'] is not None]
        ready = len(valid)==len(members)
        slots = {r['slot_mm'] for r in valid if r['slot_mm']}
        slot = next(iter(slots),0)
        weights = [bases[r['code']][slot].bar if slot and bases.get(r['code']) else 0 for r in members]
        pulses = [r['pulse_5m_multiple'] for r in members]
        p = None if not ready or len(slots)!=1 or None in pulses else ratio(sum(x*w for x,w in zip(pulses,weights)),sum(weights))
        groups.append(dict(index=key,code=key,name=name,is_control=False,cum_amt=amt,base_cum_amt=ref,
                           cum_multiple=ratio(amt,ref),pulse_5m_multiple=p,slot_mm=slot if len(slots)==1 else 0,
                           eligible=ready,quote_time=max((r.get('quote_time','') for r in valid),default=''),
                           stale=any(r.get('stale') for r in members),
                           anomaly_count=sum(abnormal(r['cum_multiple'],r['pulse_5m_multiple']) for r in valid),
                           total_count=len(members),direction_score=weighted(valid,'direction_score') if ready else None,
                           active_buy_pct=weighted(valid,'active_buy_pct'),
                           sample_days=min(r['sample_days'] for r in members),
                           constituent_codes=[r['code'] for r in members],
                           iopv_prem_pct=weighted(valid,'iopv_prem_pct')))
    for r in rows+groups:
        m = r['cum_multiple']
        gap = None if r['is_control'] else spread(r['index'],m,controls)
        label = 'CONTROL' if r['is_control'] else classify(m,r['pulse_5m_multiple'],gap,r['direction_score'])
        if not r['eligible'] and not r['is_control']:
            label = 'UNKNOWN'
        excess = (r['cum_amt']-r['base_cum_amt'])/1e8 if m is not None else None
        r.update(signal_label=label,control_spread=gap,excess_amt_yi=excess)
        count = f" {r['anomaly_count']}/{r['total_count']} 异动" if 'total_count' in r else ''
        detail = f' {m:.2f}×，超额 {excess:+.2f} 亿' if m is not None else ' 基准或行情待更新'
        prem = r['iopv_prem_pct']
        iopv = f'，溢价率 {prem:+.3f}%' if prem is not None else ''
        r['summary'] = r['name']+count+detail+iopv+'，'+LABELS[label]
    return rows,groups
