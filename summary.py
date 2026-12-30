from copy import deepcopy
import math
from statistics import median

import analyzer as a
from config import CUM_THRESHOLD, INDICES, POOL, PULSE_THRESHOLD, SCORE_THRESHOLD, SPREAD_THRESHOLD

SESSIONS = (
    ('open_1h', '早盘', '09:30-10:30', 5, 60),
    ('pre_noon', '午盘前', '10:30-11:30', 65, 120),
    ('afternoon_1h', '午后', '13:00-14:00', 125, 180),
    ('close_1h', '尾盘', '14:00-15:00', 185, 240),
)

CORE_CODES = tuple(code for code, info in POOL.items() if not info['is_control'])
CONTROL_CODES = tuple(code for code, info in POOL.items() if info['is_control'])

SIGNAL_TEXT = {
    'NORMAL': '常规波动',
    'MARKET_WIDE': '全市场普放量',
    'HIGH_CHURN': '放量分歧',
    'LIKELY_BUY': '疑似托底增持',
    'LIKELY_SELL': '疑似控市减持',
    'UNKNOWN': '数据不足',
    'CONTROL': '对照组',
}

VERDICT_LABELS = {
    'pending': '待复核',
    'confirmed': '与盘中推断一致',
    'diverged': '与盘中推断背离',
    'neutral': '中性参考',
}


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _yi(amount):
    val = _num(amount)
    return val / 1e8 if val is not None else None


def _fmt(value, digits=2, suffix='', sign=False):
    val = _num(value)
    if val is None:
        return '—'
    prefix = '+' if sign and val > 0 else ''
    return f'{prefix}{val:.{digits}f}{suffix}'


def _weighted_pairs(pairs):
    valid = [(w, x) for w, x in pairs if w is not None and w > 0 and x is not None]
    total_w = sum(w for w, _ in valid)
    return sum(w * x for w, x in valid) / total_w if total_w > 0 else None


def _pick_max_pulse(candidates):
    best_val = None
    best_time = None
    for val, ts in candidates:
        num = _num(val)
        if num is None or num < 0:
            continue
        if best_val is None or num > best_val:
            best_val = num
            best_time = ts or None
    return best_val, best_time


def _build_sessions(rows_by_code, bases, bars, is_final):
    live_slots = {}
    if not is_final:
        for code in CORE_CODES:
            row = rows_by_code.get(code)
            base = bases.get(code, {})
            code_bars = bars.get(code, {})
            if not row or not base:
                continue
            cum_amt = _num(row.get('cum_amt'))
            mm = _num(row.get('minute'))
            if cum_amt is None or mm is None or mm <= 0:
                continue
            end = min(240, math.ceil(mm / 5) * 5)
            if end in code_bars or end not in base:
                continue
            if any(not a.valid_amount(code_bars.get(k)) for k in range(5, end, 5)):
                continue
            delta = cum_amt - sum(code_bars[k] for k in range(5, end, 5))
            frac = (mm - (end - 5)) / 5
            ref = _num(base[end][1])
            if delta >= 0 and ref is not None and ref > 0 and frac > 0:
                live_slots[code] = (end, delta, ref * frac)

    result = []
    for key, label, clock_range, start_slot, end_slot in SESSIONS:
        slots = tuple(range(start_slot, end_slot + 1, 5))
        actual_sum = 0.0
        base_sum = 0.0
        paired_slots = 0
        closed_full_codes = 0
        expected_slots = len(CORE_CODES) * len(slots)

        for code in CORE_CODES:
            code_bars = bars.get(code, {})
            base = bases.get(code, {})
            code_closed = 0
            for slot in slots:
                bar_amt = code_bars.get(slot)
                bar_ref = base[slot][1] if slot in base else None
                if a.valid_amount(bar_amt) and a.valid_amount(bar_ref) and bar_ref > 0:
                    actual_sum += bar_amt
                    base_sum += bar_ref
                    paired_slots += 1
                    code_closed += 1
            live = live_slots.get(code)
            if live and start_slot <= live[0] <= end_slot:
                actual_sum += live[1]
                base_sum += live[2]
                paired_slots += 1
            if code_closed == len(slots):
                closed_full_codes += 1

        if paired_slots == 0 or base_sum <= 0:
            result.append(dict(
                key=key,
                label=label,
                range=clock_range,
                status='pending',
                amt_yi=None,
                base_amt_yi=None,
                excess_amt_yi=None,
                multiple=None,
                coverage=0.0,
            ))
            continue

        status = 'complete' if closed_full_codes == len(CORE_CODES) else 'partial'
        result.append(dict(
            key=key,
            label=label,
            range=clock_range,
            status=status,
            amt_yi=actual_sum / 1e8,
            base_amt_yi=base_sum / 1e8,
            excess_amt_yi=(actual_sum - base_sum) / 1e8,
            multiple=actual_sum / base_sum,
            coverage=round(min(1.0, paired_slots / expected_slots), 4),
        ))
    return result


def _etf_max_pulses(rows_by_code, bases, bars, snapshots):
    candidates = {code: [] for code in CORE_CODES}
    for code in CORE_CODES:
        code_bars = bars.get(code, {})
        base = bases.get(code, {})
        for slot in a.SLOTS:
            bar_amt = code_bars.get(slot)
            bar_ref = base[slot][1] if slot in base else None
            if a.valid_amount(bar_amt) and a.valid_amount(bar_ref) and bar_ref > 0:
                candidates[code].append((bar_amt / bar_ref, a.clock(slot)))
        row = rows_by_code.get(code)
        if row:
            candidates[code].append((row.get('pulse_5m_multiple'), row.get('quote_time')))
    for snap in snapshots:
        code = snap.get('code')
        if code in candidates:
            candidates[code].append((snap.get('pulse_5m_multiple'), snap.get('ts_hm')))
    return {code: _pick_max_pulse(items) for code, items in candidates.items()}


def _index_max_pulses(groups, bases, bars, alerts):
    members_by_index = {key: [c for c in CORE_CODES if POOL[c]['index'] == key] for key in INDICES}
    candidates = {key: [] for key in INDICES}
    for key, members in members_by_index.items():
        for slot in a.SLOTS:
            actuals = []
            refs = []
            for code in members:
                bar_amt = (bars.get(code) or {}).get(slot)
                bar_ref = (bases.get(code) or {}).get(slot, (None, None, None))[1]
                if a.valid_amount(bar_amt) and a.valid_amount(bar_ref) and bar_ref > 0:
                    actuals.append(bar_amt)
                    refs.append(bar_ref)
            if len(actuals) == len(members) and sum(refs) > 0:
                candidates[key].append((sum(actuals) / sum(refs), a.clock(slot)))
    for group in groups:
        key = group.get('code')
        if key in candidates:
            candidates[key].append((group.get('pulse_5m_multiple'), group.get('quote_time')))
    for item in alerts:
        if item.get('scope_type') == 'index' and item.get('scope_key') in candidates:
            candidates[item['scope_key']].append((item.get('pulse_5m_multiple'), item.get('trigger_time')))
    return {key: _pick_max_pulse(items) for key, items in candidates.items()}


def _core_aggregate_max_pulse(bases, bars):
    candidates = []
    for slot in a.SLOTS:
        actuals = []
        refs = []
        for code in CORE_CODES:
            bar_amt = (bars.get(code) or {}).get(slot)
            bar_ref = (bases.get(code) or {}).get(slot, (None, None, None))[1]
            if a.valid_amount(bar_amt) and a.valid_amount(bar_ref) and bar_ref > 0:
                actuals.append(bar_amt)
                refs.append(bar_ref)
        if len(actuals) == len(CORE_CODES) and sum(refs) > 0:
            candidates.append((sum(actuals) / sum(refs), a.clock(slot)))
    return _pick_max_pulse(candidates)


def _snapshot_fallbacks(snapshots):
    latest_by_code = {}
    for snap in snapshots:
        code = snap.get('code')
        if code not in POOL:
            continue
        prev = latest_by_code.get(code)
        if not prev or (snap.get('ts_hm') or '') >= (prev.get('ts_hm') or ''):
            latest_by_code[code] = snap
    return latest_by_code


def _build_highlights(alerts):
    if not alerts:
        return []
    ordered = sorted(alerts, key=lambda x: ((x.get('trigger_time') or ''), x.get('id') or 0))
    # 保留最具代表性的异动节点：优先指数级与高脉冲/高超额记录，同标的相近重复合并
    scored = []
    for idx, item in enumerate(ordered):
        scope_type = item.get('scope_type')
        scope_key = item.get('scope_key') or ''
        name = INDICES.get(scope_key) if scope_type == 'index' else POOL.get(scope_key, {}).get('name', scope_key)
        pulse = _num(item.get('pulse_5m_multiple'))
        excess = _num(item.get('excess_amt_yi'))
        priority = (2 if scope_type == 'index' else 1, pulse or 0.0, abs(excess or 0.0), idx)
        scored.append((priority, idx, dict(
            trigger_time=item.get('trigger_time') or '',
            scope_type=scope_type or 'etf',
            scope_key=scope_key,
            name=name or scope_key,
            signal_label=item.get('signal_label') or 'UNKNOWN',
            cum_multiple=_num(item.get('cum_multiple')),
            pulse_5m_multiple=pulse,
            excess_amt_yi=excess,
            summary=item.get('summary') or '',
        )))
    if len(scored) <= 8:
        return [entry for _, _, entry in scored]
    top = sorted(scored, key=lambda x: x[0], reverse=True)[:8]
    top.sort(key=lambda x: x[1])
    return [entry for _, _, entry in top]


def _build_headline(overview, index_items, sessions, is_final):
    prefix = '核心宽基全天' if is_final else '截至当前核心宽基'
    core_mult = overview.get('core_multiple')
    core_excess = overview.get('core_excess_amt_yi')
    spread = overview.get('overall_spread')
    dominant = overview.get('dominant_signal')
    if core_mult is None:
        return '核心宽基基准或成交数据尚不完整，待行情与历史基准补齐后复盘。'

    parts = [f"{prefix} {core_mult:.2f}×（{_fmt(core_excess, 2, ' 亿', sign=True)}）"]
    if spread is not None:
        parts.append(f"剪刀差 {spread:.2f}×")

    active_indices = [
        g['name'] for g in sorted(index_items, key=lambda x: x.get('excess_amt_yi') or -1e9, reverse=True)
        if (g.get('cum_multiple') or 0) >= CUM_THRESHOLD or (g.get('max_pulse_5m') or 0) >= PULSE_THRESHOLD
    ]
    if active_indices:
        parts.append('、'.join(active_indices[:2]) + ' 放量显著')

    peak = overview.get('peak_session')
    if peak and (peak.get('excess_amt_yi') or 0) > 0:
        parts.append(f"{peak['label']}超额突出（{_fmt(peak['excess_amt_yi'], 2, ' 亿', sign=True)}）")

    if dominant == 'MARKET_WIDE':
        parts.append('对照组同步放量，偏全市场普放量')
    elif dominant in ('LIKELY_BUY', 'LIKELY_SELL', 'HIGH_CHURN'):
        parts.append(f"整体偏向{SIGNAL_TEXT[dominant]}")
    elif dominant == 'UNKNOWN' and a.abnormal(core_mult, overview.get('core_max_pulse_5m')):
        parts.append('定向放量显著但缺盘口方向数据，待份额复核')
    else:
        parts.append('整体呈常规波动')
    return '，'.join(parts) + '。'


def apply_t1_verification(summary, t1_items, verified_at=None):
    updated = deepcopy(summary)
    trade_date = updated.get('trade_date')
    matched = [
        item for item in (t1_items or [])
        if item.get('trade_date') == trade_date
        and item.get('code') in POOL
        and not POOL[item['code']]['is_control']
        and _num(item.get('delta_shares')) is not None
    ]
    if not matched:
        updated['t1_verification'] = dict(
            status='pending',
            verdict='pending',
            verdict_label=VERDICT_LABELS['pending'],
            verdict_text='待次日上交所 T+1 官方份额披露后自动回填核验。',
            verified_at=None,
            previous_date=None,
            count=0,
            delta_shares=None,
            delta_shares_yi=None,
            est_flow_yi=None,
            items=[],
            disclaimer='份额为全市场申赎结果，无法直接确认单一持有人交易。',
        )
        updated['t1_verified_at'] = None
        return updated

    delta_shares = sum(int(round(_num(i['delta_shares']))) for i in matched)
    flows = [_num(i.get('est_flow_yi')) for i in matched if _num(i.get('est_flow_yi')) is not None]
    est_flow_yi = sum(flows) if flows else None
    previous_date = next((i.get('previous_date') for i in matched if i.get('previous_date')), None)

    overview = updated.get('overview') or {}
    indices = updated.get('indices') or []
    dom = overview.get('dominant_signal')
    if dom == 'LIKELY_BUY':
        inferred = 'buy'
    elif dom == 'LIKELY_SELL':
        inferred = 'sell'
    else:
        idx_buy = any(g.get('signal_label') == 'LIKELY_BUY' for g in indices)
        idx_sell = any(g.get('signal_label') == 'LIKELY_SELL' for g in indices)
        inferred = 'buy' if idx_buy and not idx_sell else 'sell' if idx_sell and not idx_buy else None

    if delta_shares == 0:
        verdict = 'neutral'
        verdict_text = '次日沪市核心 ETF 官方份额净变动持平。'
    elif inferred == 'buy' and delta_shares > 0:
        verdict = 'confirmed'
        verdict_text = f'与盘中推断一致：盘中偏向疑似增持，次日沪市核心 ETF 净申购 {_fmt(delta_shares / 1e8, 3, " 亿份", sign=True)}。'
    elif inferred == 'buy' and delta_shares < 0:
        verdict = 'diverged'
        verdict_text = f'与盘中推断背离：盘中偏向疑似增持，但次日沪市核心 ETF 净赎回 {_fmt(delta_shares / 1e8, 3, " 亿份", sign=True)}，建议结合做市与套利盘复核。'
    elif inferred == 'sell' and delta_shares < 0:
        verdict = 'confirmed'
        verdict_text = f'与盘中推断一致：盘中偏向疑似减持，次日沪市核心 ETF 净赎回 {_fmt(delta_shares / 1e8, 3, " 亿份", sign=True)}。'
    elif inferred == 'sell' and delta_shares > 0:
        verdict = 'diverged'
        verdict_text = f'与盘中推断背离：盘中偏向疑似减持，但次日沪市核心 ETF 净申购 {_fmt(delta_shares / 1e8, 3, " 亿份", sign=True)}，建议结合做市与套利盘复核。'
    else:
        direction = '净申购' if delta_shares > 0 else '净赎回'
        verdict = 'neutral'
        verdict_text = f'中性参考：盘中未形成单边方向信号，次日沪市核心 ETF {direction} {_fmt(delta_shares / 1e8, 3, " 亿份", sign=True)}。'

    detail_items = [
        dict(
            code=i['code'],
            name=POOL[i['code']]['name'],
            shares=int(round(_num(i['shares']))) if _num(i.get('shares')) is not None else None,
            delta_shares=int(round(_num(i['delta_shares']))),
            delta_shares_yi=_num(i['delta_shares']) / 1e8,
            est_flow_yi=_num(i.get('est_flow_yi')),
        )
        for i in sorted(matched, key=lambda x: abs(_num(x.get('delta_shares')) or 0), reverse=True)
    ]

    updated['t1_verification'] = dict(
        status='verified',
        verdict=verdict,
        verdict_label=VERDICT_LABELS[verdict],
        verdict_text=verdict_text,
        verified_at=verified_at,
        previous_date=previous_date,
        count=len(detail_items),
        delta_shares=delta_shares,
        delta_shares_yi=delta_shares / 1e8,
        est_flow_yi=est_flow_yi,
        items=detail_items,
        disclaimer='份额为全市场申赎结果，无法直接确认单一持有人交易。',
    )
    updated['t1_verified_at'] = verified_at
    return updated


def build_summary(trade_date, rows, groups, bases, bars, snapshots, alerts, t1_items=None, *,
                  is_final=False, generated_at=None, quote_time=''):
    rows_by_code = {r['code']: r for r in rows}
    snap_fallback = _snapshot_fallbacks(snapshots)
    etf_pulses = _etf_max_pulses(rows_by_code, bases, bars, snapshots)
    index_pulses = _index_max_pulses(groups, bases, bars, alerts)
    sessions = _build_sessions(rows_by_code, bases, bars, is_final)

    core_rows = [rows_by_code[c] for c in CORE_CODES if c in rows_by_code]
    control_rows = [rows_by_code[c] for c in CONTROL_CODES if c in rows_by_code]

    # 聚合核心总览
    valid_core_amt = [_num(r.get('cum_amt')) for r in core_rows]
    valid_core_ref = [_num(r.get('base_cum_amt')) for r in core_rows]
    if core_rows and None not in valid_core_amt and None not in valid_core_ref and sum(valid_core_ref) > 0:
        core_amt = sum(valid_core_amt)
        core_ref = sum(valid_core_ref)
        core_multiple = core_amt / core_ref
        core_excess_yi = (core_amt - core_ref) / 1e8
    else:
        paired = [(a_v, b_v) for a_v, b_v in zip(valid_core_amt, valid_core_ref) if a_v is not None and b_v is not None and b_v > 0]
        core_amt = sum(x for x, _ in paired) if paired else None
        core_ref = sum(y for _, y in paired) if paired else None
        core_multiple = (core_amt / core_ref) if core_amt is not None and core_ref else None
        core_excess_yi = ((core_amt - core_ref) / 1e8) if core_amt is not None and core_ref is not None else None

    ctrl_mult_map = {
        r['code']: _num(r.get('cum_multiple'))
        for r in control_rows
        if _num(r.get('cum_multiple')) is not None and _num(r.get('cum_multiple')) > 0
    }
    ctrl_mults = list(ctrl_mult_map.values())
    control_median_multiple = median(ctrl_mults) if ctrl_mults else None
    overall_spread = (core_multiple / control_median_multiple) if core_multiple is not None and control_median_multiple else None

    def _row_metric(row, field):
        val = _num(row.get(field))
        if val is not None:
            return val
        fb = snap_fallback.get(row['code'])
        return _num(fb.get(field)) if fb else None

    overall_direction = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'direction_score')) for r in core_rows)
    overall_iopv = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'iopv_prem_pct')) for r in core_rows)

    core_agg_pulse, core_agg_pulse_time = _core_aggregate_max_pulse(bases, bars)
    dominant_signal = a.classify(core_multiple, core_agg_pulse, overall_spread, overall_direction)

    buy_alerts = sum(1 for item in alerts if item.get('signal_label') == 'LIKELY_BUY')
    sell_alerts = sum(1 for item in alerts if item.get('signal_label') == 'LIKELY_SELL')
    churn_alerts = sum(1 for item in alerts if item.get('signal_label') == 'HIGH_CHURN')

    active_sessions = [s for s in sessions if s['excess_amt_yi'] is not None]
    peak_session = None
    if active_sessions:
        top_s = max(active_sessions, key=lambda x: x['excess_amt_yi'])
        peak_session = dict(
            key=top_s['key'],
            label=top_s['label'],
            range=top_s['range'],
            excess_amt_yi=top_s['excess_amt_yi'],
            multiple=top_s['multiple'],
        )

    overview = dict(
        core_amt_yi=_yi(core_amt),
        core_base_amt_yi=_yi(core_ref),
        core_multiple=_num(core_multiple),
        core_excess_amt_yi=_num(core_excess_yi),
        core_max_pulse_5m=_num(core_agg_pulse),
        core_max_pulse_time=core_agg_pulse_time,
        control_median_multiple=_num(control_median_multiple),
        overall_spread=_num(overall_spread),
        overall_direction_score=_num(overall_direction),
        overall_iopv_prem_pct=_num(overall_iopv),
        alert_count=len(alerts),
        buy_alert_count=buy_alerts,
        sell_alert_count=sell_alerts,
        churn_alert_count=churn_alerts,
        peak_session=peak_session,
        dominant_signal=dominant_signal,
    )

    # 六大宽基复盘
    index_items = []
    for g in groups:
        code = g['code']
        members = [rows_by_code[c] for c in g.get('constituent_codes', []) if c in rows_by_code]
        max_pulse, max_pulse_time = index_pulses.get(code, (None, None))
        cum_mult = _num(g.get('cum_multiple'))
        ctrl_spread = _num(g.get('control_spread'))
        if ctrl_spread is None and cum_mult is not None and ctrl_mult_map:
            ctrl_spread = _num(a.spread(code, cum_mult, ctrl_mult_map))
        direction = _num(g.get('direction_score'))
        if direction is None:
            direction = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'direction_score')) for r in members)
        iopv = _num(g.get('iopv_prem_pct'))
        if iopv is None:
            iopv = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'iopv_prem_pct')) for r in members)
        active_buy = _num(g.get('active_buy_pct'))
        if active_buy is None:
            active_buy = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'active_buy_pct')) for r in members)
        anomaly_count = g.get('anomaly_count', 0)
        if not g.get('eligible') and anomaly_count == 0:
            anomaly_count = sum(
                1 for r in members
                if a.abnormal(_num(r.get('cum_multiple')), etf_pulses.get(r['code'], (None, None))[0])
            )
        label = g.get('signal_label') or 'UNKNOWN'
        if label == 'UNKNOWN' and cum_mult is not None:
            label = a.classify(cum_mult, max_pulse, ctrl_spread, direction)
        index_items.append(dict(
            code=code,
            name=g['name'],
            cum_amt_yi=_yi(g.get('cum_amt')),
            base_cum_amt_yi=_yi(g.get('base_cum_amt')),
            cum_multiple=cum_mult,
            excess_amt_yi=_num(g.get('excess_amt_yi')),
            control_spread=ctrl_spread,
            direction_score=_num(direction),
            iopv_prem_pct=_num(iopv),
            active_buy_pct=_num(active_buy),
            signal_label=label,
            anomaly_count=anomaly_count,
            total_count=g.get('total_count', len(members)),
            max_pulse_5m=_num(max_pulse),
            max_pulse_time=max_pulse_time,
        ))

    # 个基 Top 榜与对照组
    excess_candidates = []
    pulse_candidates = []
    for r in core_rows:
        code = r['code']
        excess = _num(r.get('excess_amt_yi'))
        if excess is not None:
            excess_candidates.append(dict(
                code=code,
                name=r['name'],
                cum_amt_yi=_yi(r.get('cum_amt')),
                cum_multiple=_num(r.get('cum_multiple')),
                excess_amt_yi=excess,
                pct_chg=_num(r.get('pct_chg')),
                signal_label=r.get('signal_label') or 'UNKNOWN',
            ))
        mp, mt = etf_pulses.get(code, (None, None))
        if mp is not None:
            pulse_candidates.append(dict(
                code=code,
                name=r['name'],
                max_pulse_5m=mp,
                max_pulse_time=mt,
                cum_multiple=_num(r.get('cum_multiple')),
                excess_amt_yi=excess,
                signal_label=r.get('signal_label') or 'UNKNOWN',
            ))

    top_excess = sorted(excess_candidates, key=lambda x: x['excess_amt_yi'], reverse=True)[:3]
    top_pulse = sorted(pulse_candidates, key=lambda x: x['max_pulse_5m'], reverse=True)[:3]

    controls = [
        dict(
            code=r['code'],
            name=r['name'],
            cum_amt_yi=_yi(r.get('cum_amt')),
            base_cum_amt_yi=_yi(r.get('base_cum_amt')),
            cum_multiple=_num(r.get('cum_multiple')),
            excess_amt_yi=_num(r.get('excess_amt_yi')),
            pct_chg=_num(r.get('pct_chg')),
        )
        for r in control_rows
    ]

    # 完整度评估
    bars_full_count = sum(1 for c in CORE_CODES if len(bars.get(c, {})) == 48)
    official_close_count = sum(
        1 for r in core_rows
        if r.get('official') and (r.get('quote_time') or '') >= '15:00:00'
    )
    snapshot_count = len(snapshots)
    iopv_sample_count = sum(1 for s in snapshots if _num(s.get('iopv_prem_pct')) is not None)
    baseline_days = min(((r.get('sample_days') or 0) for r in core_rows), default=0)

    if not is_final:
        comp_status = 'intraday_preview'
        comp_label = '盘中实时预览（非最终收盘）'
    elif bars_full_count == len(CORE_CODES) and snapshot_count > 0:
        comp_status = 'complete'
        comp_label = '完整收盘复盘（含盘口采样）'
    elif bars_full_count == len(CORE_CODES):
        comp_status = 'partial_bars'
        comp_label = '完整成交额复盘（缺盘中盘口/IOPV 采样）'
    else:
        comp_status = 'limited'
        comp_label = f'部分收盘复盘（{bars_full_count}/{len(CORE_CODES)} 满 48 柱）'

    completeness = dict(
        status=comp_status,
        label=comp_label,
        bars_full_count=bars_full_count,
        official_close_count=official_close_count,
        core_total=len(CORE_CODES),
        snapshot_count=snapshot_count,
        iopv_sample_count=iopv_sample_count,
        baseline_days=baseline_days,
    )

    headline = _build_headline(overview, index_items, sessions, is_final)
    highlights = _build_highlights(alerts)

    payload = dict(
        trade_date=trade_date,
        generated_at=generated_at,
        quote_time=quote_time,
        is_final=bool(is_final),
        completeness=completeness,
        headline=headline,
        overview=overview,
        sessions=sessions,
        indices=index_items,
        rankings=dict(top_excess=top_excess, top_pulse=top_pulse),
        controls=controls,
        highlights=highlights,
        t1_verified_at=None,
    )
    return apply_t1_verification(payload, t1_items, verified_at=generated_at if t1_items else None)


def render_markdown(summary):
    trade_date = summary.get('trade_date') or '未知日期'
    mode = '收盘总结' if summary.get('is_final') else '盘中预览'
    comp = summary.get('completeness') or {}
    ov = summary.get('overview') or {}
    t1 = summary.get('t1_verification') or {}

    lines = [
        f'# 国家队宽基 ETF {mode}（{trade_date}）',
        '',
        f'> {summary.get("headline") or "暂无结论"}',
        '',
        f'- 生成时间：{summary.get("generated_at") or "—"}　|　行情时点：{summary.get("quote_time") or "—"}　|　完整度：{comp.get("label") or "—"}',
        '',
        '## 一、全天核心总览',
        '',
        '| 指标 | 数值 |',
        '| :--- | ---: |',
        f'| 核心 12 只成交额 | {_fmt(ov.get("core_amt_yi"), 2, " 亿")} |',
        f'| 20 日基准成交额 | {_fmt(ov.get("core_base_amt_yi"), 2, " 亿")} |',
        f'| 全天总倍量 / 净超额 | {_fmt(ov.get("core_multiple"), 2, "×")} / {_fmt(ov.get("core_excess_amt_yi"), 2, " 亿", sign=True)} |',
        f'| 对照组中位数 / 全天剪刀差 | {_fmt(ov.get("control_median_multiple"), 2, "×")} / {_fmt(ov.get("overall_spread"), 2, "×")} |',
        f'| 成交额加权方向分 / IOPV 溢价 | {_fmt(ov.get("overall_direction_score"), 1, "", sign=True)} / {_fmt(ov.get("overall_iopv_prem_pct"), 3, "%", sign=True)} |',
        f'| 方向预警次数（增持/减持/分歧） | {ov.get("alert_count", 0)}（{ov.get("buy_alert_count", 0)} / {ov.get("sell_alert_count", 0)} / {ov.get("churn_alert_count", 0)}） |',
        f'| 综合定性 | {SIGNAL_TEXT.get(ov.get("dominant_signal"), "待更新")} |',
        '',
        '## 二、四时段资金节奏（核心 12 只）',
        '',
        '| 时段 | 时间区间 | 状态 | 实际额（亿） | 20 日基准（亿） | 时段倍量 | 超额（亿） |',
        '| :--- | :--- | :--- | ---: | ---: | ---: | ---: |',
    ]
    status_map = {'complete': '完整', 'partial': '部分', 'pending': '未开始'}
    for s in summary.get('sessions') or []:
        lines.append(
            f'| {s["label"]} | {s["range"]} | {status_map.get(s["status"], s["status"])} | '
            f'{_fmt(s["amt_yi"])} | {_fmt(s["base_amt_yi"])} | {_fmt(s["multiple"], 2, "×")} | '
            f'{_fmt(s["excess_amt_yi"], 2, "", sign=True)} |'
        )

    lines += [
        '',
        '## 三、六大宽基复盘',
        '',
        '| 宽基 | 累计额（亿） | 倍量 | 超额（亿） | 剪刀差 | 最高 5m 脉冲 | 方向分 | IOPV 溢价 | 定性 |',
        '| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |',
    ]
    for g in summary.get('indices') or []:
        pulse_str = _fmt(g.get('max_pulse_5m'), 2, '×')
        if g.get('max_pulse_5m') is not None and g.get('max_pulse_time'):
            pulse_str += f' ({g["max_pulse_time"]})'
        lines.append(
            f'| {g["name"]} | {_fmt(g["cum_amt_yi"])} | {_fmt(g["cum_multiple"], 2, "×")} | '
            f'{_fmt(g["excess_amt_yi"], 2, "", sign=True)} | {_fmt(g["control_spread"], 2, "×")} | '
            f'{pulse_str} | {_fmt(g["direction_score"], 1, "", sign=True)} | '
            f'{_fmt(g["iopv_prem_pct"], 3, "%", sign=True)} | {SIGNAL_TEXT.get(g.get("signal_label"), "待更新")} |'
        )

    rankings = summary.get('rankings') or {}
    lines += ['', '## 四、个基 Top 榜与对照组', '']
    lines.append('**超额成交额 Top 3（核心池）**')
    top_ex = rankings.get('top_excess') or []
    if top_ex:
        for idx, r in enumerate(top_ex, 1):
            lines.append(
                f'{idx}. `{r["code"]}` {r["name"]}：超额 {_fmt(r["excess_amt_yi"], 2, " 亿", sign=True)}，'
                f'倍量 {_fmt(r["cum_multiple"], 2, "×")}，涨跌 {_fmt(r["pct_chg"], 2, "%", sign=True)}'
            )
    else:
        lines.append('- 暂无有效数据')

    lines += ['', '**5m 脉冲峰值 Top 3（核心池）**']
    top_p = rankings.get('top_pulse') or []
    if top_p:
        for idx, r in enumerate(top_p, 1):
            at = f'（{r["max_pulse_time"]}）' if r.get('max_pulse_time') else ''
            lines.append(
                f'{idx}. `{r["code"]}` {r["name"]}：峰值 {_fmt(r["max_pulse_5m"], 2, "×")}{at}，'
                f'全天倍量 {_fmt(r["cum_multiple"], 2, "×")}'
            )
    else:
        lines.append('- 暂无有效数据')

    lines += ['', '**对照组参考**']
    for r in summary.get('controls') or []:
        lines.append(
            f'- `{r["code"]}` {r["name"]}：累计 {_fmt(r["cum_amt_yi"], 2, " 亿")}，'
            f'倍量 {_fmt(r["cum_multiple"], 2, "×")}，超额 {_fmt(r["excess_amt_yi"], 2, " 亿", sign=True)}'
        )

    lines += ['', '## 五、关键异动时间线', '']
    highlights = summary.get('highlights') or []
    if highlights:
        for h in highlights:
            p_str = f'，5m 脉冲 {_fmt(h["pulse_5m_multiple"], 2, "×")}' if h.get('pulse_5m_multiple') is not None else ''
            lines.append(f'- `{h["trigger_time"]}` [{SIGNAL_TEXT.get(h["signal_label"], h["signal_label"])}] {h["summary"]}{p_str}')
    else:
        lines.append('- 当日无方向性异动预警记录')

    lines += ['', '## 六、T+1 官方份额复核', '']
    lines.append(f'- 核验状态：**{t1.get("verdict_label") or "待复核"}** — {t1.get("verdict_text") or "待更新"}')
    if t1.get('status') == 'verified':
        lines.append(
            f'- 变动周期：{t1.get("previous_date") or "前期未知"} → {trade_date}（沪市核心 {t1.get("count", 0)} 只），'
            f'净变动 {_fmt(t1.get("delta_shares_yi"), 3, " 亿份", sign=True)}，粗估资金流 {_fmt(t1.get("est_flow_yi"), 2, " 亿", sign=True)}'
        )
        for item in t1.get('items') or []:
            lines.append(
                f'  - `{item["code"]}` {item["name"]}：{_fmt(item.get("delta_shares_yi"), 3, " 亿份", sign=True)}'
                f'（粗估 {_fmt(item.get("est_flow_yi"), 2, " 亿", sign=True)}）'
            )

    lines += [
        '',
        '---',
        f'*数据口径：累计 ≥ {CUM_THRESHOLD}× 或 5m 脉冲 ≥ {PULSE_THRESHOLD}× 触发异动；剪刀差 ≥ {SPREAD_THRESHOLD}× 且方向分 ±{SCORE_THRESHOLD} 判定疑似增减持。异常成交额与份额变化均不代表单一主体交易，仅供研究。*',
    ]
    return '\n'.join(lines) + '\n'
