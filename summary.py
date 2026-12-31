from copy import deepcopy
import logging
from statistics import median
import threading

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
    return a.finite_num(value)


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
            base = bases.get(code) or {}
            code_bars = bars.get(code) or {}
            if not row:
                continue
            amt = _num(row.get('cum_amt'))
            t = _num(row.get('minute'))
            if amt is None or t is None or t <= 0:
                continue
            end = a.slot_end(t)
            if end in code_bars:
                continue
            if any(not a.valid_amount(code_bars.get(k)) for k in range(5, end, 5)):
                continue
            delta = amt - sum(code_bars[k] for k in range(5, end, 5))
            if delta < 0:
                continue
            slot_base = base.get(end)
            scaled_ref = (slot_base.bar * (t - (end - 5)) / 5) if slot_base and a.valid_amount(slot_base.bar) else None
            live_slots[code] = (end, delta, scaled_ref if scaled_ref and scaled_ref > 0 else None)

    result = []
    for key, label, clock_range, start_slot, end_slot in SESSIONS:
        slots = tuple(range(start_slot, end_slot + 1, 5))
        actual_sum = 0.0
        base_sum = 0.0
        actual_slots = 0
        paired_slots = 0
        closed_full_codes = 0
        expected_slots = len(CORE_CODES) * len(slots)

        for code in CORE_CODES:
            code_bars = bars.get(code) or {}
            base = bases.get(code) or {}
            code_closed = 0
            for slot in slots:
                bar_amt = code_bars.get(slot)
                slot_base = base.get(slot)
                bar_ref = slot_base.bar if slot_base else None
                if a.valid_amount(bar_amt):
                    actual_sum += bar_amt
                    actual_slots += 1
                    code_closed += 1
                    if a.valid_amount(bar_ref) and bar_ref > 0:
                        base_sum += bar_ref
                        paired_slots += 1
            live = live_slots.get(code)
            if live and start_slot <= live[0] <= end_slot:
                actual_sum += live[1]
                actual_slots += 1
                if live[2] is not None:
                    base_sum += live[2]
                    paired_slots += 1
            if code_closed == len(slots):
                closed_full_codes += 1

        if actual_slots == 0:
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

        all_paired = paired_slots == actual_slots and base_sum > 0
        status = 'complete' if closed_full_codes == len(CORE_CODES) else 'partial'
        result.append(dict(
            key=key,
            label=label,
            range=clock_range,
            status=status,
            amt_yi=actual_sum / 1e8,
            base_amt_yi=(base_sum / 1e8) if all_paired else None,
            excess_amt_yi=((actual_sum - base_sum) / 1e8) if all_paired else None,
            multiple=(actual_sum / base_sum) if all_paired else None,
            coverage=round(min(1.0, actual_slots / expected_slots), 4),
        ))
    return result


def _etf_max_pulses(rows_by_code, bases, bars, snapshots, is_final=False):
    candidates = {code: [] for code in CORE_CODES}
    full_codes = set()
    covered_slots = {code: set() for code in CORE_CODES}
    for code in CORE_CODES:
        code_bars = bars.get(code) or {}
        base = bases.get(code) or {}
        if is_final and len(code_bars) == 48:
            full_codes.add(code)
        for slot in a.SLOTS:
            bar_amt = code_bars.get(slot)
            slot_base = base.get(slot)
            bar_ref = slot_base.bar if slot_base else None
            if a.valid_amount(bar_amt):
                covered_slots[code].add(slot)
                if a.valid_amount(bar_ref) and bar_ref > 0:
                    candidates[code].append((bar_amt / bar_ref, a.clock(slot)))
        if code not in full_codes:
            row = rows_by_code.get(code)
            if row:
                row_slot = row.get('slot_mm') or (a.slot_end(row['minute']) if _num(row.get('minute')) else 0)
                if row_slot and (not is_final or row.get('official') or a.valid_amount(code_bars.get(row_slot))):
                    covered_slots[code].add(row_slot)
                    if _num(row.get('pulse_5m_multiple')) is not None:
                        candidates[code].append((row.get('pulse_5m_multiple'), row.get('quote_time')))
    for snap in snapshots:
        code = snap.get('code')
        if code not in candidates or code in full_codes:
            continue
        snap_ts = snap.get('ts_hm') or ''
        snap_slot = a.slot_end(a.minute(snap_ts)) if snap_ts else 0
        # 已由收柱或最新基准重算覆盖的槽位，不再混入旧基准快照里的历史 pulse。
        if snap_slot and snap_slot in covered_slots[code]:
            continue
        candidates[code].append((snap.get('pulse_5m_multiple'), snap_ts))
    return {code: _pick_max_pulse(items) for code, items in candidates.items()}


def _live_index_pulse(members, bases):
    valid = [r for r in members if r.get('eligible') and _num(r.get('cum_amt')) is not None]
    if not members or len(valid) != len(members):
        return None, ''
    slots = {r.get('slot_mm') for r in valid if r.get('slot_mm')}
    slot = next(iter(slots), 0)
    pulses = [_num(r.get('pulse_5m_multiple')) for r in valid]
    if len(slots) != 1 or not slot or None in pulses:
        return None, ''
    weights = [bases[r['code']][slot].bar if bases.get(r['code']) and slot in bases[r['code']] else 0 for r in valid]
    live_p = a.ratio(sum(x * w for x, w in zip(pulses, weights)), sum(weights))
    qt = max((r.get('quote_time') or '' for r in valid), default='')
    return live_p, qt


def _index_max_pulses(groups, bases, bars, alerts, is_final=False, rows_by_code=None):
    members_by_index = {key: [c for c in CORE_CODES if POOL[c]['index'] == key] for key in INDICES}
    candidates = {key: [] for key in INDICES}
    full_keys = set()
    covered_slots = {key: set() for key in INDICES}
    for key, members in members_by_index.items():
        if is_final and members and all(len((bars.get(c) or {})) == 48 for c in members):
            full_keys.add(key)
        for slot in a.SLOTS:
            actuals = []
            refs = []
            have_bars = 0
            for code in members:
                bar_amt = (bars.get(code) or {}).get(slot)
                slot_base = (bases.get(code) or {}).get(slot)
                bar_ref = slot_base.bar if slot_base else None
                if a.valid_amount(bar_amt):
                    have_bars += 1
                    if a.valid_amount(bar_ref) and bar_ref > 0:
                        actuals.append(bar_amt)
                        refs.append(bar_ref)
            if have_bars == len(members):
                covered_slots[key].add(slot)
            if len(actuals) == len(members) and sum(refs) > 0:
                candidates[key].append((sum(actuals) / sum(refs), a.clock(slot)))
        if key not in full_keys and rows_by_code and members:
            m_rows = [rows_by_code[c] for c in members if c in rows_by_code]
            live_p, qt = _live_index_pulse(m_rows, bases)
            m_slots = {r.get('slot_mm') for r in m_rows if r.get('slot_mm')}
            if len(m_rows) == len(members) and len(m_slots) == 1:
                covered_slots[key].add(next(iter(m_slots)))
            if live_p is not None:
                candidates[key].append((live_p, qt))
    for group in groups:
        key = group.get('code')
        if key not in candidates or key in full_keys:
            continue
        g_slot = group.get('slot_mm') or (a.slot_end(a.minute(group['quote_time'])) if group.get('quote_time') else 0)
        if g_slot and g_slot in covered_slots[key]:
            continue
        candidates[key].append((group.get('pulse_5m_multiple'), group.get('quote_time')))
    for item in alerts:
        key = item.get('scope_key')
        if item.get('scope_type') != 'index' or key not in candidates or key in full_keys:
            continue
        t_ts = item.get('trigger_time') or ''
        t_slot = a.slot_end(a.minute(t_ts)) if t_ts else 0
        if t_slot and t_slot in covered_slots[key]:
            continue
        candidates[key].append((item.get('pulse_5m_multiple'), t_ts))
    return {key: _pick_max_pulse(items) for key, items in candidates.items()}


def _core_aggregate_max_pulse(bases, bars):
    candidates = []
    for slot in a.SLOTS:
        actuals = []
        refs = []
        for code in CORE_CODES:
            bar_amt = (bars.get(code) or {}).get(slot)
            slot_base = (bases.get(code) or {}).get(slot)
            bar_ref = slot_base.bar if slot_base else None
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


def _is_official_close(row):
    return bool(row.get('official') and (row.get('quote_time') or '') >= '15:00:00')


def _enrich_rows(rows, bases, bars, snapshots, is_final):
    """合并当日最新已确认正式快照与完整 48 根 5m 收柱，避免分批回传或回退行情冲掉已确认收盘数据。"""
    snap_latest = _snapshot_fallbacks(snapshots)
    enriched = []
    full_day_codes = set()
    promoted_codes = set()
    metric_fields = ('price', 'pct_chg', 'iopv', 'iopv_prem_pct',
                     'active_buy_pct', 'ob_imbalance_pct', 'direction_score')
    for r in rows:
        code = r['code']
        copy = dict(r)
        code_bars = bars.get(code) or {}
        base = bases.get(code) or {}
        has_full_bars = len(code_bars) == 48
        snap = snap_latest.get(code)
        snap_ts = (snap.get('ts_hm') or '') if snap else ''
        row_official = bool(copy.get('official'))
        row_ts = (copy.get('quote_time') or '') if row_official else ''
        row_any_ts = copy.get('quote_time') or ''

        # 终版优先采用同日更新的正式收盘快照（或更新的盘口采样）；盘中预览绝不用更早快照覆盖更新的历史兜底成交额，但同秒允许正式快照补齐历史兜底行。
        if is_final:
            promote_snap = bool(snap and snap_ts and (not row_official or snap_ts > row_ts))
        else:
            promote_snap = bool(snap and snap_ts and (snap_ts > row_any_ts or (snap_ts == row_any_ts and not row_official)))

        if promote_snap:
            promoted_codes.add(code)
            copy['official'] = True
            copy['eligible'] = True
            copy['quote_time'] = snap_ts
            copy['minute'] = a.minute(snap_ts)
            copy['slot_mm'] = a.slot_end(copy['minute'])
            # 正式快照整组替换盘口字段，绝不把更旧回退行情的残余字段混入更新时间戳。
            for field in metric_fields:
                copy[field] = _num(snap.get(field))
            snap_amt = _num(snap.get('cum_amt'))
            if snap_amt is not None:
                copy['cum_amt'] = snap_amt
        elif snap and row_official and snap_ts == row_ts:
            restored_factor = False
            for field in metric_fields:
                if _num(copy.get(field)) is None and _num(snap.get(field)) is not None:
                    copy[field] = _num(snap.get(field))
                    if field in ('iopv_prem_pct', 'active_buy_pct', 'ob_imbalance_pct'):
                        restored_factor = True
            if restored_factor:
                snap_dir = _num(snap.get('direction_score'))
                copy['direction_score'] = snap_dir if snap_dir is not None else a.direction_score(copy)

        official_close = _is_official_close(copy)
        if is_final and not copy.get('official'):
            # 纯历史终版清除未经正式确认的行情盘口字段与未确认累计额，防止非正式/未来行情污染终版内容与脉冲榜。
            for field in metric_fields:
                copy[field] = None
            if not has_full_bars:
                copy['cum_amt'] = None
                copy['eligible'] = False
        if is_final and has_full_bars and (_num(copy.get('cum_amt')) is None or not official_close):
            amt = sum(code_bars[slot] for slot in a.SLOTS if a.valid_amount(code_bars.get(slot)))
            copy['cum_amt'] = amt
            copy['minute'] = 240
            copy['slot_mm'] = 240
            copy['eligible'] = True

        # 基准与衍生指标严格基于当前最新基准计算；缺基准时显式置空，禁止从历史快照反推基准。
        amt = _num(copy.get('cum_amt'))
        mm = _num(copy.get('minute'))
        if is_final:
            if 240 in base:
                ref = base[240].cum
                copy['base_cum_amt'] = ref
                copy['sample_days'] = base[240].days
                copy['cum_multiple'] = a.ratio(amt, ref)
                copy['excess_amt_yi'] = (amt - ref) / 1e8 if amt is not None and ref is not None else None
            else:
                copy['base_cum_amt'] = None
                copy['sample_days'] = 0
                copy['cum_multiple'] = None
                copy['excess_amt_yi'] = None
        else:
            ref = a.interpolate(base, mm) if base and mm else None
            if ref is not None:
                copy['base_cum_amt'] = ref
                copy['sample_days'] = base[5].days if 5 in base else (copy.get('sample_days') or 0)
                copy['cum_multiple'] = a.ratio(amt, ref)
                copy['excess_amt_yi'] = (amt - ref) / 1e8 if amt is not None else None
            else:
                copy['base_cum_amt'] = None
                copy['sample_days'] = 0
                copy['cum_multiple'] = None
                copy['excess_amt_yi'] = None

        # 统一用当前基准重算每个标的的当前/末窗脉冲：终版优先采用已确认第 240 柱，其次才用正式收盘累计额推导。
        if is_final and a.valid_amount(code_bars.get(240)):
            bar_240 = code_bars.get(240)
            slot_base = base.get(240)
            copy['slot_mm'] = 240
            copy['eligible'] = True
            copy['pulse_5m_multiple'] = (
                a.ratio(bar_240, slot_base.bar)
                if slot_base and a.valid_amount(slot_base.bar) else None
            )
        elif is_final and not official_close:
            copy['pulse_5m_multiple'] = None
        elif amt is not None and mm and base:
            end = a.slot_end(mm)
            if a.valid_amount(code_bars.get(end)):
                slot_base = base.get(end)
                copy['pulse_5m_multiple'] = (
                    a.ratio(code_bars[end], slot_base.bar)
                    if slot_base and a.valid_amount(slot_base.bar) else None
                )
            else:
                live_pulse = a.pulse(amt, code_bars, base, mm)
                if live_pulse is not None:
                    copy['pulse_5m_multiple'] = live_pulse
                elif promote_snap and all(a.valid_amount(code_bars.get(k)) for k in range(5, end, 5)):
                    # 前序柱齐全但 a.pulse 返回 None 说明基准为 0 或增量为负（无效脉冲），不得回退旧基准快照脉冲。
                    copy['pulse_5m_multiple'] = None
                elif promote_snap:
                    copy['pulse_5m_multiple'] = _num(snap.get('pulse_5m_multiple'))
                else:
                    copy['pulse_5m_multiple'] = None
        else:
            copy['pulse_5m_multiple'] = None

        if (not is_final) or (_num(copy.get('cum_amt')) is not None and (official_close or has_full_bars)):
            full_day_codes.add(code)
        enriched.append(copy)
    return enriched, full_day_codes, promoted_codes


def build_summary(trade_date, rows, groups, bases, bars, snapshots, alerts, t1_items=None, *,
                  is_final=False, generated_at=None, quote_time=''):
    rows, full_day_codes, promoted_codes = _enrich_rows(rows, bases, bars, snapshots, is_final)
    official_quote_times = {
        r['code']: (r.get('quote_time') or '')
        for r in rows
        if _is_official_close(r) and _num(r.get('cum_amt')) is not None
    }
    if is_final:
        if official_quote_times:
            quote_time = max(official_quote_times.values())
        else:
            # 纯历史终版仅从已确认收柱推导行情时点，不采信非正式/未来实时时间戳。
            max_slot = max((max(code_bars) for code_bars in (bars or {}).values() if code_bars), default=0)
            quote_time = (a.clock(max_slot) + ':00') if max_slot else ''
    else:
        quote_time = max([quote_time or '', *(r.get('quote_time') or '' for r in rows if r.get('official'))], default='')
    rows_by_code = {r['code']: r for r in rows}
    snap_fallback = _snapshot_fallbacks(snapshots)
    etf_pulses = _etf_max_pulses(rows_by_code, bases, bars, snapshots, is_final=is_final)
    index_pulses = _index_max_pulses(groups, bases, bars, alerts, is_final=is_final, rows_by_code=rows_by_code)
    sessions = _build_sessions(rows_by_code, bases, bars, is_final)

    core_rows = [rows_by_code[c] for c in CORE_CODES if c in rows_by_code]
    control_rows = [rows_by_code[c] for c in CONTROL_CODES if c in rows_by_code]

    # 聚合核心总览：收盘总结仅统计已确认全天成交额（正式收盘或满 48 柱），避免盘中回退快照污染总额或虚高覆盖数。
    core_full_rows = [r for r in core_rows if r['code'] in full_day_codes]
    valid_core_amt = [_num(r.get('cum_amt')) for r in core_full_rows]
    valid_core_ref = [_num(r.get('base_cum_amt')) for r in core_full_rows]
    core_amt_coverage = sum(1 for v in valid_core_amt if v is not None)
    core_paired_coverage = sum(
        1 for a_v, b_v in zip(valid_core_amt, valid_core_ref)
        if a_v is not None and b_v is not None and b_v > 0
    )
    core_amt = sum(v for v in valid_core_amt if v is not None) if core_amt_coverage > 0 else None
    if core_full_rows and core_paired_coverage == len(CORE_CODES):
        core_ref = sum(valid_core_ref)
        core_multiple = core_amt / core_ref if core_amt is not None and core_ref > 0 else None
        core_excess_yi = (core_amt - core_ref) / 1e8 if core_amt is not None else None
    else:
        core_ref = None
        core_multiple = None
        core_excess_yi = None

    ctrl_mult_map = {
        r['code']: _num(r.get('cum_multiple'))
        for r in control_rows
        if r['code'] in full_day_codes
        and _num(r.get('cum_multiple')) is not None and _num(r.get('cum_multiple')) > 0
    }
    control_coverage = len(ctrl_mult_map)
    ctrl_mults = list(ctrl_mult_map.values())
    control_median_multiple = median(ctrl_mults) if ctrl_mults else None
    overall_spread = (core_multiple / control_median_multiple) if core_multiple is not None and control_median_multiple else None

    def _row_metric(row, field):
        val = _num(row.get(field))
        if val is not None:
            return val
        fb = snap_fallback.get(row['code'])
        return _num(fb.get(field)) if fb else None

    for r in core_rows:
        code = r['code']
        if is_final and code not in full_day_codes:
            continue
        etf_mult = _num(r.get('cum_multiple'))
        # 终版按全天峰值定性；盘中预览按当前窗口脉冲定性，避免历史峰值回落或断流重算基准后残留旧信号。
        etf_pulse = etf_pulses.get(code, (None, None))[0] if is_final else _num(r.get('pulse_5m_multiple'))
        etf_spread = (
            _num(a.spread(r.get('index') or POOL[code]['index'], etf_mult, ctrl_mult_map))
            if etf_mult is not None and ctrl_mult_map else None
        )
        etf_dir = _num(r.get('direction_score')) if is_final else _row_metric(r, 'direction_score')
        r['control_spread'] = etf_spread
        r['signal_label'] = a.classify(etf_mult, etf_pulse, etf_spread, etf_dir)

    overall_direction = _weighted_pairs(
        (_num(r.get('cum_amt')), _num(r.get('direction_score')) if is_final else _row_metric(r, 'direction_score'))
        for r in core_full_rows
    )
    overall_iopv = _weighted_pairs(
        (_num(r.get('cum_amt')), _num(r.get('iopv_prem_pct')) if is_final else _row_metric(r, 'iopv_prem_pct'))
        for r in core_full_rows
    )

    core_agg_pulse, core_agg_pulse_time = _core_aggregate_max_pulse(bases, bars)
    core_live_pulse, core_live_time = _live_index_pulse(core_rows, bases)
    core_all_full = all(len((bars.get(c) or {})) == 48 for c in CORE_CODES)
    if (not is_final or not core_all_full) and core_live_pulse is not None:
        core_agg_pulse, core_agg_pulse_time = _pick_max_pulse([
            (core_agg_pulse, core_agg_pulse_time),
            (core_live_pulse, core_live_time),
        ])
    # 终版总览按全天核心聚合峰值定性（未满 48 柱时纳入可推导的末窗聚合脉冲）；盘中预览按当前窗口核心聚合脉冲定性。
    overview_pulse_for_signal = core_agg_pulse if is_final else core_live_pulse
    dominant_signal = a.classify(core_multiple, overview_pulse_for_signal, overall_spread, overall_direction)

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
        members_full = bool(members) and all(r['code'] in full_day_codes for r in members)
        if is_final and not members_full:
            g_amt = g_ref = cum_mult = excess_yi = ctrl_spread = None
            full_members = [r for r in members if r['code'] in full_day_codes]
            direction = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'direction_score')) for r in full_members)
            iopv = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'iopv_prem_pct')) for r in full_members)
            active_buy = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'active_buy_pct')) for r in full_members)
            anomaly_count = sum(
                1 for r in full_members
                if a.abnormal(_num(r.get('cum_multiple')), etf_pulses.get(r['code'], (None, None))[0])
            )
            label = 'UNKNOWN'
        elif is_final:
            g_amt = (
                sum(_num(r.get('cum_amt')) for r in members)
                if members and all(_num(r.get('cum_amt')) is not None for r in members)
                else None
            )
            g_ref = (
                sum(_num(r.get('base_cum_amt')) for r in members)
                if members and all(_num(r.get('base_cum_amt')) is not None for r in members)
                else None
            )
            cum_mult = a.ratio(g_amt, g_ref)
            excess_yi = (g_amt - g_ref) / 1e8 if g_amt is not None and g_ref is not None else None
            ctrl_spread = _num(a.spread(code, cum_mult, ctrl_mult_map)) if cum_mult is not None and ctrl_mult_map else None
            # 终版宽基盘口仅由合并后的成分行计算，不从未校验时点的原始分组回填旧盘口。
            direction = _weighted_pairs((_num(r.get('cum_amt')), _num(r.get('direction_score'))) for r in members)
            iopv = _weighted_pairs((_num(r.get('cum_amt')), _num(r.get('iopv_prem_pct'))) for r in members)
            active_buy = _weighted_pairs((_num(r.get('cum_amt')), _num(r.get('active_buy_pct'))) for r in members)
            anomaly_count = sum(
                1 for r in members
                if a.abnormal(_num(r.get('cum_multiple')), etf_pulses.get(r['code'], (None, None))[0])
            )
            label = a.classify(cum_mult, max_pulse, ctrl_spread, direction)
        else:
            g_amt = (
                sum(_num(r.get('cum_amt')) for r in members)
                if members and all(_num(r.get('cum_amt')) is not None for r in members)
                else None
            )
            g_ref = (
                sum(_num(r.get('base_cum_amt')) for r in members)
                if members and all(_num(r.get('base_cum_amt')) is not None for r in members)
                else None
            )
            cum_mult = a.ratio(g_amt, g_ref)
            excess_yi = (g_amt - g_ref) / 1e8 if g_amt is not None and g_ref is not None else None
            ctrl_spread = _num(a.spread(code, cum_mult, ctrl_mult_map)) if cum_mult is not None and ctrl_mult_map else None
            direction = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'direction_score')) for r in members)
            if direction is None:
                direction = _num(g.get('direction_score'))
            iopv = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'iopv_prem_pct')) for r in members)
            if iopv is None:
                iopv = _num(g.get('iopv_prem_pct'))
            active_buy = _weighted_pairs((_num(r.get('cum_amt')), _row_metric(r, 'active_buy_pct')) for r in members)
            if active_buy is None:
                active_buy = _num(g.get('active_buy_pct'))
            live_idx_pulse, _ = _live_index_pulse(members, bases)
            anomaly_count = sum(
                1 for r in members
                if a.abnormal(_num(r.get('cum_multiple')), _num(r.get('pulse_5m_multiple')))
            )
            label = a.classify(cum_mult, live_idx_pulse, ctrl_spread, direction)
        index_items.append(dict(
            code=code,
            name=g['name'],
            cum_amt_yi=_yi(g_amt),
            base_cum_amt_yi=_yi(g_ref),
            cum_multiple=cum_mult,
            excess_amt_yi=excess_yi,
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
        is_full = code in full_day_codes
        excess = _num(r.get('excess_amt_yi')) if is_full else None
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
                cum_multiple=_num(r.get('cum_multiple')) if is_full else None,
                excess_amt_yi=excess,
                signal_label=(r.get('signal_label') or 'UNKNOWN') if is_full else 'UNKNOWN',
            ))

    top_excess = sorted(excess_candidates, key=lambda x: x['excess_amt_yi'], reverse=True)[:3]
    top_pulse = sorted(pulse_candidates, key=lambda x: x['max_pulse_5m'], reverse=True)[:3]

    controls = [
        dict(
            code=r['code'],
            name=r['name'],
            cum_amt_yi=_yi(r.get('cum_amt')) if r['code'] in full_day_codes else None,
            base_cum_amt_yi=_yi(r.get('base_cum_amt')) if r['code'] in full_day_codes else None,
            cum_multiple=_num(r.get('cum_multiple')) if r['code'] in full_day_codes else None,
            excess_amt_yi=_num(r.get('excess_amt_yi')) if r['code'] in full_day_codes else None,
            pct_chg=_num(r.get('pct_chg')),
        )
        for r in control_rows
    ]

    # 完整度评估
    bars_full_count = sum(1 for c in CORE_CODES if len(bars.get(c, {})) == 48)
    bars_slot_count = sum(len(bars.get(c, {})) for c in CORE_CODES)
    official_close_count = sum(1 for r in core_rows if _is_official_close(r))
    official_control_count = sum(1 for r in control_rows if _is_official_close(r))
    snapshot_count = len(snapshots)
    iopv_sample_count = sum(1 for s in snapshots if _num(s.get('iopv_prem_pct')) is not None)
    baseline_days = min(((r.get('sample_days') or 0) for r in core_rows), default=0)
    control_baseline_days = min(((r.get('sample_days') or 0) for r in control_rows), default=0)

    if not is_final:
        comp_status = 'intraday_preview'
        comp_label = '盘中实时预览（非最终收盘）'
    elif (bars_full_count == len(CORE_CODES) and core_paired_coverage == len(CORE_CODES)
          and control_coverage == len(CONTROL_CODES)
          and official_close_count == len(CORE_CODES) and snapshot_count > 0):
        comp_status = 'complete'
        comp_label = '完整收盘复盘（含盘口采样）'
    elif bars_full_count == len(CORE_CODES) and core_amt_coverage == len(CORE_CODES):
        comp_status = 'partial_bars'
        comp_label = '完整成交额复盘（缺对照组/盘口或部分基准）'
    else:
        comp_status = 'limited'
        comp_label = f'部分收盘复盘（{bars_full_count}/{len(CORE_CODES)} 满 48 柱）'

    completeness = dict(
        status=comp_status,
        label=comp_label,
        core_amt_coverage=core_amt_coverage,
        core_paired_coverage=core_paired_coverage,
        control_coverage=control_coverage,
        control_total=len(CONTROL_CODES),
        official_control_count=official_control_count,
        bars_full_count=bars_full_count,
        bars_slot_count=bars_slot_count,
        official_close_count=official_close_count,
        core_total=len(CORE_CODES),
        snapshot_count=snapshot_count,
        iopv_sample_count=iopv_sample_count,
        baseline_days=baseline_days,
        control_baseline_days=control_baseline_days,
        official_quote_times=official_quote_times,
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

    core_total = comp.get('core_total') or len(CORE_CODES)
    amt_cov = comp.get('core_amt_coverage')
    core_amt_label = (
        f'核心已确认成交额（{amt_cov}/{core_total} 只）'
        if amt_cov is not None and amt_cov < core_total
        else f'核心 {core_total} 只成交额'
    )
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
        f'| {core_amt_label} | {_fmt(ov.get("core_amt_yi"), 2, " 亿")} |',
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


def _summary_content(item):
    if not item:
        return None
    return {k: v for k, v in item.items() if k not in ('generated_at', 't1_verified_at', 't1_verification')}


def summary_quality(item):
    if not item or not item.get('is_final'):
        return (-1, -1, -1, -1, -1, -1, -1, -1, -1, -1)
    comp = item.get('completeness') or {}
    amt_cov = comp.get('core_amt_coverage')
    if amt_cov is None:
        amt_cov = max(comp.get('bars_full_count', 0), comp.get('official_close_count', 0))
    paired_cov = comp.get('core_paired_coverage')
    if paired_cov is None:
        paired_cov = amt_cov if comp.get('baseline_days', 0) > 0 else 0
    ctrl_cov = comp.get('control_coverage')
    if ctrl_cov is None:
        ctrl_cov = sum(
            1 for c in (item.get('controls') or [])
            if _num(c.get('cum_multiple')) is not None and _num(c.get('cum_multiple')) > 0
        )
    official_ctrl = comp.get('official_control_count')
    if official_ctrl is None:
        official_ctrl = ctrl_cov if comp.get('status') == 'complete' else 0
    ctrl_base_days = comp.get('control_baseline_days')
    if ctrl_base_days is None:
        ctrl_base_days = comp.get('baseline_days', 0) if ctrl_cov == len(CONTROL_CODES) else 0
    bars_full = comp.get('bars_full_count', 0)
    bars_slots = comp.get('bars_slot_count')
    if bars_slots is None:
        bars_slots = bars_full * 48
    return (
        amt_cov,
        paired_cov,
        ctrl_cov,
        bars_full,
        bars_slots,
        comp.get('official_close_count', 0),
        official_ctrl,
        comp.get('baseline_days', 0),
        ctrl_base_days,
        1 if comp.get('snapshot_count', 0) > 0 else 0,
    )


def summary_meta(item):
    if not item:
        return None
    comp = item.get('completeness')
    comp_status = comp.get('status') if isinstance(comp, dict) else comp
    return dict(
        trade_date=item.get('trade_date'),
        generated_at=item.get('generated_at'),
        is_final=bool(item.get('is_final')),
        completeness=comp_status,
        headline=item.get('headline', ''),
        t1_verified_at=item.get('t1_verified_at'),
    )


def _close_readiness(rows, bars, snapshots=None):
    bars_full = sum(1 for c in CORE_CODES if len((bars or {}).get(c, {})) == 48)
    snap_latest = _snapshot_fallbacks(snapshots or [])
    rows_by_code = {r.get('code'): r for r in (rows or []) if r.get('code')}
    core_close = 0
    ctrl_close = 0
    for code, info in POOL.items():
        snap = snap_latest.get(code)
        snap_close = bool(snap and (snap.get('ts_hm') or '') >= '15:00:00' and _num(snap.get('cum_amt')) is not None)
        row = rows_by_code.get(code)
        row_close = bool(row and _is_official_close(row) and _num(row.get('cum_amt')) is not None)
        if snap_close or row_close:
            if info['is_control']:
                ctrl_close += 1
            else:
                core_close += 1
    all_official = core_close == len(CORE_CODES) and ctrl_close == len(CONTROL_CODES)
    return bars_full, core_close, all_official


class SummaryManager:
    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        recent = self.store.list_summaries(1)
        self._latest = summary_meta(recent[0]) if recent else None

    def latest_meta(self):
        with self._lock:
            return dict(self._latest) if self._latest else None

    def list_recent(self, limit=30):
        return self.store.list_summaries(limit)

    def _refresh_latest_locked(self):
        recent = self.store.list_summaries(1)
        self._latest = summary_meta(recent[0]) if recent else None

    def _build_from_state(self, state, dt, *, is_final):
        snap, bases, bars, _t = state
        date = snap.get('trade_date')
        rows = snap.get('etfs') or []
        if not date or not rows or not any(r.get('cum_amt') is not None for r in rows):
            return None
        return build_summary(
            date, rows, snap.get('indices') or [], bases, bars,
            self.store.snapshots_for_date(date),
            self.store.alerts_for_date(date),
            self.store.shares_for_date(date),
            is_final=is_final,
            generated_at=dt.strftime('%Y-%m-%d %H:%M:%S'),
            quote_time=snap.get('quote_time', ''),
        )

    def preview(self, state, dt):
        return self._build_from_state(state, dt, is_final=False)

    def get(self, date=None, *, live=False, state=None, dt=None):
        if live:
            return self.preview(state, dt) if state is not None and dt is not None else None
        if date:
            item = self.store.load_summary(date)
            if item:
                return item
            if state is not None and dt is not None and date == state[0].get('trade_date'):
                return self.preview(state, dt)
            return None
        item = self.store.load_summary()
        if item:
            return item
        return self.preview(state, dt) if state is not None and dt is not None else None

    def maybe_record_close(self, date, dt, *, latest, stale, rows, groups, bases, bars, quote_time, force=False):
        if not date:
            return None
        raw_bars_full = sum(1 for c in CORE_CODES if len((bars or {}).get(c, {})) == 48)
        if a.phase(dt) != 'close' and raw_bars_full < len(CORE_CODES):
            return None
        with self._lock:
            existing = self.store.load_summary(date)
            snapshots = self.store.snapshots_for_date(date)
            bars_full, core_close, all_official = _close_readiness(rows, bars, snapshots)
            close_live = (
                a.phase(dt) == 'close'
                and (
                    all_official
                    or (existing and existing.get('is_final') and core_close > 0)
                    or (core_close > 0 and dt.strftime('%H:%M') >= '15:02')
                )
            )
            # 满 48 柱时，无论是断流历史兜底还是收盘后实时源滞后，都允许补算或升级归档。
            close_hist = bars_full == len(CORE_CODES) and (not latest or a.phase(dt) == 'close')
            if not (close_live or close_hist):
                return None
            item = build_summary(
                date, rows, groups, bases, bars,
                snapshots,
                self.store.alerts_for_date(date),
                self.store.shares_for_date(date),
                is_final=True,
                generated_at=dt.strftime('%Y-%m-%d %H:%M:%S'),
                quote_time=quote_time,
            )
            if existing and existing.get('is_final'):
                cur_q = summary_quality(item)
                prev_q = summary_quality(existing)
                if cur_q < prev_q:
                    return existing
                if cur_q == prev_q:
                    cur_qt = item.get('quote_time') or ''
                    prev_qt = existing.get('quote_time') or ''
                    cur_times = (item.get('completeness') or {}).get('official_quote_times') or {}
                    prev_times = (existing.get('completeness') or {}).get('official_quote_times') or {}
                    if cur_times and prev_times:
                        regressed = any(cur_times.get(c, '') < ts for c, ts in prev_times.items())
                        advanced = any(ts > prev_times.get(c, '') for c, ts in cur_times.items())
                    else:
                        regressed = cur_qt < prev_qt
                        advanced = cur_qt > prev_qt
                    if regressed:
                        return existing
                    if not force and not advanced and _summary_content(item) == _summary_content(existing):
                        return existing
            self.store.save_summary(item)
            self._refresh_latest_locked()
            logging.info('生成收盘总结 %s (%s)', date, item['completeness']['status'])
            return item

    def generate(self, state_or_getter, dt):
        with self._lock:
            state = state_or_getter() if callable(state_or_getter) else state_or_getter
            snap, _bases, bars, _t = state
            date = snap.get('trade_date')
            if not date:
                return None
            rows = snap.get('etfs') or []
            snapshots = self.store.snapshots_for_date(date)
            bars_full, core_close, all_official = _close_readiness(rows, bars, snapshots)
            live_close_ok = (
                a.phase(dt) == 'close'
                and (
                    all_official
                    or (core_close > 0 and (dt.strftime('%H:%M') >= '15:02'
                        or (not snap.get('stale') and (snap.get('quote_time') or '') >= '15:00:00')))
                )
            )
            can_finalize = live_close_ok or bars_full == len(CORE_CODES)
            existing = self.store.load_summary(date)
            item = self._build_from_state(state, dt, is_final=can_finalize)
            if not item:
                return existing
            if not can_finalize:
                return item
            if existing and existing.get('is_final'):
                cur_q = summary_quality(item)
                prev_q = summary_quality(existing)
                if snap.get('stale') or cur_q < prev_q:
                    return existing
                # 同质量下禁止更早行情时点或更早生成时间倒退覆盖更新终版。
                if cur_q == prev_q and (
                    (item.get('quote_time') or '', item.get('generated_at') or '')
                    < (existing.get('quote_time') or '', existing.get('generated_at') or '')
                ):
                    return existing
            self.store.save_summary(item)
            self._refresh_latest_locked()
            return item

    def backfill_t1(self, trade_date, verified_at):
        if not trade_date:
            return None
        with self._lock:
            existing = self.store.load_summary(trade_date)
            if not existing:
                return None
            verified = apply_t1_verification(
                existing,
                self.store.shares_for_date(trade_date),
                verified_at=verified_at,
            )
            self.store.save_summary(verified)
            self._refresh_latest_locked()
            logging.info('回填 T+1 份额复核 %s (%s)', trade_date, verified['t1_verification']['verdict'])
            return verified
