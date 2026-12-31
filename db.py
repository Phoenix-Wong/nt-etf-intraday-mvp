from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3

from analyzer import ALERTS, BaselineSlot, SLOTS, clock, valid_amount
from config import POOL, TZ

FIELDS = ('code price pct_chg cum_amt iopv iopv_prem_pct active_buy_pct ob_imbalance_pct '
          'cum_multiple pulse_5m_multiple direction_score signal_label').split()
SLOT_SET = frozenset(SLOTS)
SLOT_STR = {str(s): s for s in SLOTS}


def _parse_slot(raw_slot):
    if type(raw_slot) is int and raw_slot in SLOT_SET:
        return raw_slot
    if type(raw_slot) is str and raw_slot in SLOT_STR:
        return SLOT_STR[raw_slot]
    return None


def _valid_trade_date(date):
    if not isinstance(date, str) or len(date) != 10:
        return False
    try:
        day = datetime.strptime(date, '%Y-%m-%d')
    except ValueError:
        return False
    return day.weekday() < 5 and day.date().isoformat() == date


def _cutoff_str(cutoff):
    if cutoff is None:
        return None
    if isinstance(cutoff, datetime):
        if cutoff.tzinfo is not None:
            cutoff = cutoff.astimezone(TZ)
        return cutoff.strftime('%Y-%m-%d %H:%M:%S')
    text = str(cutoff).strip()
    if not text:
        raise ValueError(f'无效的截止时间格式: {cutoff!r}')
    iso = text.replace('Z', '+00:00')
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f'无效的截止时间格式: {cutoff!r}') from exc
    if dt.tzinfo is not None:
        dt = dt.astimezone(TZ)
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def _sanitize_bars(raw_by_code, cutoff=None):
    limit = _cutoff_str(cutoff)
    cleaned = {}
    if not isinstance(raw_by_code, dict):
        return cleaned
    for code, days in raw_by_code.items():
        if code not in POOL or not isinstance(days, dict):
            continue
        for date, values in days.items():
            if not _valid_trade_date(date) or not isinstance(values, dict):
                continue
            bars = {}
            for raw_slot, amount in values.items():
                slot = _parse_slot(raw_slot)
                if slot is None or not valid_amount(amount):
                    continue
                if limit is not None and date + ' ' + clock(slot) + ':00' >= limit:
                    continue
                # 统一存为有限浮点，避免超过 SQLite 64 位整型上限的合法大整数触发 OverflowError。
                bars[slot] = float(amount)
            if bars:
                cleaned.setdefault(code, {})[date] = bars
    return cleaned


class MonitorStore:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / 'monitor.db'
        self.legacy_history_path = self.data_dir / 'history.json'

    @contextmanager
    def connect(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=8)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def init(self, cutoff=None):
        with self.connect() as con:
            con.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS closed_bars_5m(
              code TEXT,trade_date TEXT,slot_mm INTEGER,amount REAL,
              PRIMARY KEY(code,trade_date,slot_mm));
            CREATE TABLE IF NOT EXISTS baseline_5m(
              code TEXT,slot_mm INTEGER,median_cum_amt REAL,median_bar_amt REAL,sample_days INTEGER,
              updated_date TEXT,PRIMARY KEY(code,slot_mm));
            CREATE TABLE IF NOT EXISTS intraday_snapshots(
              trade_date TEXT,ts_hm TEXT,code TEXT,price REAL,pct_chg REAL,cum_amt REAL,iopv REAL,
              iopv_prem_pct REAL,active_buy_pct REAL,ob_imbalance_pct REAL,cum_multiple REAL,
              pulse_5m_multiple REAL,direction_score REAL,signal_label TEXT,PRIMARY KEY(trade_date,ts_hm,code));
            CREATE TABLE IF NOT EXISTS intraday_alerts(
              id INTEGER PRIMARY KEY,trade_date TEXT,trigger_time TEXT,scope_type TEXT,scope_key TEXT,
              signal_label TEXT,cum_multiple REAL,excess_amt_yi REAL,iopv_prem_pct REAL,
              direction_score REAL,summary TEXT,pulse_5m_multiple REAL);
            CREATE INDEX IF NOT EXISTS alert_window ON intraday_alerts(
              trade_date,scope_type,scope_key,signal_label,trigger_time);
            CREATE TABLE IF NOT EXISTS t1_share_checks(
              trade_date TEXT,code TEXT,shares INTEGER,delta_shares INTEGER,est_flow_yi REAL,
              fetched_at TEXT,PRIMARY KEY(trade_date,code));
            CREATE TABLE IF NOT EXISTS daily_summaries(
              trade_date TEXT PRIMARY KEY,generated_at TEXT,is_final INTEGER,completeness TEXT,
              headline TEXT,payload_json TEXT,t1_verified_at TEXT);
            ''')
            con.execute('BEGIN IMMEDIATE')
            if 'previous_date' not in {r[1] for r in con.execute('PRAGMA table_info(t1_share_checks)')}:
                con.execute('ALTER TABLE t1_share_checks ADD COLUMN previous_date TEXT')
            if 'pulse_5m_multiple' not in {r[1] for r in con.execute('PRAGMA table_info(intraday_alerts)')}:
                con.execute('ALTER TABLE intraday_alerts ADD COLUMN pulse_5m_multiple REAL')
            migrated = self._migrate_legacy_history(con, cutoff)
        if migrated is not None:
            backup = self._next_backup_path()
            try:
                self.legacy_history_path.rename(backup)
                if migrated > 0:
                    logging.info('已将旧 history.json（%d 条收柱）导入 SQLite 并备份至 %s', migrated, backup.name)
                else:
                    logging.info('旧 history.json 无有效收柱，已归档至 %s', backup.name)
            except OSError:
                logging.warning('旧 history.json 已处理，但重命名备份失败')

    def _next_backup_path(self):
        base = self.legacy_history_path.with_name(self.legacy_history_path.name + '.migrated')
        if not base.exists():
            return base
        idx = 1
        while True:
            candidate = self.legacy_history_path.with_name(f'{self.legacy_history_path.name}.migrated.{idx}')
            if not candidate.exists():
                return candidate
            idx += 1

    def _migrate_legacy_history(self, con, cutoff):
        if not self.legacy_history_path.exists():
            return None
        if con.execute('SELECT 1 FROM closed_bars_5m LIMIT 1').fetchone():
            return None
        try:
            raw = json.loads(self.legacy_history_path.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            logging.warning('跳过损坏的旧版 history.json 迁移')
            return None
        if not isinstance(raw, dict) or raw.get('version') != 2 or not isinstance(raw.get('closed'), dict):
            logging.warning('跳过非 version 2 的旧版 history.json 迁移')
            return None
        cleaned = _sanitize_bars(raw['closed'], cutoff=cutoff)
        rows = [
            (code, date, slot, amount)
            for code, days in cleaned.items()
            for date, bars in days.items()
            for slot, amount in bars.items()
        ]
        if rows:
            con.executemany('INSERT OR IGNORE INTO closed_bars_5m VALUES(?,?,?,?)', rows)
        return len(rows)

    def save_closed_bars(self, fresh_by_code, cutoff=None):
        cleaned = _sanitize_bars(fresh_by_code, cutoff=cutoff)
        rows = [
            (code, date, slot, amount)
            for code, days in cleaned.items()
            for date, bars in days.items()
            for slot, amount in bars.items()
        ]
        if rows:
            with self.connect() as con:
                con.executemany('REPLACE INTO closed_bars_5m VALUES(?,?,?,?)', rows)
        return cleaned

    def load_closed_bars(self, max_days=24, cutoff=None):
        if max_days is not None and max_days <= 0:
            return {}
        limit = _cutoff_str(cutoff)
        history = {}
        valid_dates = {}
        # 按标的升序、日期倒序流式扫描，每个标的收满 max_days 个有效日期后直接跳过更早历史以控峰值内存。
        with self.connect() as con:
            cur = con.execute('SELECT code,trade_date,slot_mm,amount FROM closed_bars_5m ORDER BY code ASC,trade_date DESC,slot_mm ASC')
            for r in cur:
                code, date, slot, amount = r[0], r[1], r[2], r[3]
                if code not in POOL:
                    continue
                code_days = history.get(code)
                if max_days is not None and code_days is not None and date not in code_days and len(code_days) >= max_days:
                    continue
                ok_date = valid_dates.get(date)
                if ok_date is None:
                    ok_date = _valid_trade_date(date)
                    valid_dates[date] = ok_date
                if not ok_date:
                    continue
                if type(slot) is not int or slot not in SLOT_SET or not valid_amount(amount):
                    continue
                if limit is not None and date + ' ' + clock(slot) + ':00' >= limit:
                    continue
                history.setdefault(code, {}).setdefault(date, {})[slot] = amount
        for code, days in list(history.items()):
            history[code] = dict(sorted(days.items()))
        return history

    def save_base(self, bases, date):
        with self.connect() as con:
            con.executemany('REPLACE INTO baseline_5m VALUES(?,?,?,?,?,?)',
                [(code, slot, *values, date) for code, base in bases.items() for slot, values in base.items()])

    def load_base(self, date):
        bases = {}
        with self.connect() as con:
            for r in con.execute('SELECT * FROM baseline_5m WHERE updated_date=?', (date,)):
                if (type(r[1]) is int and r[1] in SLOT_SET and valid_amount(r[2]) and valid_amount(r[3])
                        and type(r[4]) is int and 1 <= r[4] <= 20):
                    bases.setdefault(r[0], {})[r[1]] = BaselineSlot(*r[2:5])
        return bases

    def record(self, date, hm, rows, groups):
        def allowed(r):
            return r.get('official', True) and not r.get('stale', False)

        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            dropped_factor = set()
            for r in rows:
                if not (r.get('price') and allowed(r)):
                    continue
                trigger = r.get('quote_time') or hm
                prev = con.execute('''SELECT iopv_prem_pct, active_buy_pct, ob_imbalance_pct
                    FROM intraday_snapshots WHERE trade_date=? AND ts_hm=? AND code=?''',
                    (date, trigger, r['code'])).fetchone()
                if prev and (
                    (r.get('iopv_prem_pct') is None and prev[0] is not None)
                    or (r.get('active_buy_pct') is None and prev[1] is not None)
                    or (r.get('ob_imbalance_pct') is None and prev[2] is not None)
                ):
                    dropped_factor.add((trigger, r['code']))
            # 同时间戳重复写入时保留已有非空盘口字段；若新批次丢失盘口因子，则保留原方向分与标签避免反向覆盖。
            con.executemany('''INSERT INTO intraday_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(trade_date, ts_hm, code) DO UPDATE SET
                    price=COALESCE(excluded.price, intraday_snapshots.price),
                    pct_chg=COALESCE(excluded.pct_chg, intraday_snapshots.pct_chg),
                    cum_amt=COALESCE(excluded.cum_amt, intraday_snapshots.cum_amt),
                    iopv=COALESCE(excluded.iopv, intraday_snapshots.iopv),
                    iopv_prem_pct=COALESCE(excluded.iopv_prem_pct, intraday_snapshots.iopv_prem_pct),
                    active_buy_pct=COALESCE(excluded.active_buy_pct, intraday_snapshots.active_buy_pct),
                    ob_imbalance_pct=COALESCE(excluded.ob_imbalance_pct, intraday_snapshots.ob_imbalance_pct),
                    cum_multiple=COALESCE(excluded.cum_multiple, intraday_snapshots.cum_multiple),
                    pulse_5m_multiple=COALESCE(excluded.pulse_5m_multiple, intraday_snapshots.pulse_5m_multiple),
                    direction_score=CASE
                        WHEN (excluded.iopv_prem_pct IS NULL AND intraday_snapshots.iopv_prem_pct IS NOT NULL)
                          OR (excluded.active_buy_pct IS NULL AND intraday_snapshots.active_buy_pct IS NOT NULL)
                          OR (excluded.ob_imbalance_pct IS NULL AND intraday_snapshots.ob_imbalance_pct IS NOT NULL)
                        THEN COALESCE(intraday_snapshots.direction_score, excluded.direction_score)
                        ELSE COALESCE(excluded.direction_score, intraday_snapshots.direction_score)
                    END,
                    signal_label=CASE
                        WHEN (excluded.iopv_prem_pct IS NULL AND intraday_snapshots.iopv_prem_pct IS NOT NULL)
                          OR (excluded.active_buy_pct IS NULL AND intraday_snapshots.active_buy_pct IS NOT NULL)
                          OR (excluded.ob_imbalance_pct IS NULL AND intraday_snapshots.ob_imbalance_pct IS NOT NULL)
                        THEN COALESCE(intraday_snapshots.signal_label, excluded.signal_label)
                        ELSE COALESCE(excluded.signal_label, intraday_snapshots.signal_label)
                    END''',
                [(date, r.get('quote_time') or hm, *(r.get(k) for k in FIELDS))
                 for r in rows if r.get('price') and allowed(r)])
            dropped_codes = {code for _ts, code in dropped_factor}
            for scope, items in [('index', groups), ('etf', rows)]:
                for r in items:
                    if not allowed(r) or r['signal_label'] not in ALERTS or r.get('is_control'):
                        continue
                    trigger = r.get('quote_time') or hm
                    if scope == 'etf' and (trigger, r['code']) in dropped_factor:
                        continue
                    if scope == 'index' and any(c in dropped_codes for c in r.get('constituent_codes', [])):
                        continue
                    since = (datetime.fromisoformat(date + 'T' + trigger) - timedelta(minutes=5)).strftime('%H:%M:%S')
                    key = (date, scope, r['code'], r['signal_label'])
                    if con.execute('''SELECT 1 FROM intraday_alerts WHERE trade_date=? AND scope_type=?
                        AND scope_key=? AND signal_label=? AND trigger_time>?''', (*key, since)).fetchone():
                        continue
                    con.execute('''INSERT INTO intraday_alerts(
                        trade_date,trigger_time,scope_type,scope_key,signal_label,cum_multiple,
                        excess_amt_yi,iopv_prem_pct,direction_score,summary,pulse_5m_multiple)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                        (date, trigger, *key[1:], r['cum_multiple'], r['excess_amt_yi'], r['iopv_prem_pct'],
                         r['direction_score'], r['summary'], r.get('pulse_5m_multiple')))

    def alerts(self, limit=30):
        with self.connect() as con:
            return [dict(r) for r in con.execute('SELECT * FROM intraday_alerts ORDER BY id DESC LIMIT ?', (limit,))]

    def premiums(self, date):
        with self.connect() as con:
            return [dict(r) for r in con.execute('''SELECT code,ts_hm,cum_amt,iopv_prem_pct
              FROM intraday_snapshots WHERE trade_date=? AND iopv_prem_pct IS NOT NULL ORDER BY ts_hm''', (date,))]

    def save_shares(self, items, stamp):
        with self.connect() as con:
            con.executemany('REPLACE INTO t1_share_checks VALUES(?,?,?,?,?,?,?)',
                [(r['trade_date'], r['code'], r['shares'], r['delta_shares'], r['est_flow_yi'], stamp, r['previous_date'])
                 for r in items])

    def latest_shares(self):
        with self.connect() as con:
            return [dict(r) for r in con.execute('''SELECT * FROM t1_share_checks
                WHERE fetched_at=(SELECT MAX(fetched_at) FROM t1_share_checks)
                ORDER BY code''')]

    def snapshots_for_date(self, date):
        with self.connect() as con:
            return [dict(r) for r in con.execute('''SELECT * FROM intraday_snapshots
                WHERE trade_date=? ORDER BY ts_hm ASC, code ASC''', (date,))]

    def alerts_for_date(self, date):
        with self.connect() as con:
            return [dict(r) for r in con.execute('''SELECT * FROM intraday_alerts
                WHERE trade_date=? ORDER BY trigger_time ASC, id ASC''', (date,))]

    def shares_for_date(self, date):
        with self.connect() as con:
            return [dict(r) for r in con.execute('''SELECT * FROM t1_share_checks
                WHERE trade_date=? ORDER BY code ASC''', (date,))]

    def save_summary(self, item):
        payload = json.dumps(item, ensure_ascii=False, allow_nan=False)
        comp = item.get('completeness')
        comp_status = comp.get('status') if isinstance(comp, dict) else str(comp or '')
        with self.connect() as con:
            con.execute('''REPLACE INTO daily_summaries(
                trade_date,generated_at,is_final,completeness,headline,payload_json,t1_verified_at)
                VALUES(?,?,?,?,?,?,?)''',
                (item['trade_date'], item.get('generated_at'), int(bool(item.get('is_final'))),
                 comp_status, item.get('headline', ''), payload, item.get('t1_verified_at')))

    def load_summary(self, date=None):
        with self.connect() as con:
            if date:
                row = con.execute('SELECT payload_json FROM daily_summaries WHERE trade_date=?', (date,)).fetchone()
            else:
                row = con.execute('SELECT payload_json FROM daily_summaries ORDER BY trade_date DESC LIMIT 1').fetchone()
            if not row:
                return None
            try:
                return json.loads(row['payload_json'])
            except ValueError:
                return None

    def list_summaries(self, limit=30):
        with self.connect() as con:
            rows = con.execute('''SELECT trade_date,generated_at,is_final,completeness,headline,t1_verified_at
                FROM daily_summaries ORDER BY trade_date DESC LIMIT ?''', (limit,)).fetchall()
            return [dict(r, is_final=bool(r['is_final'])) for r in rows]
