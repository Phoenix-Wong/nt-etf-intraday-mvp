from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import sqlite3

from config import ROOT
from analyzer import ALERTS, SLOTS, valid_amount

PATH = ROOT/'data'/'monitor.db'
FIELDS = ('code price pct_chg cum_amt iopv iopv_prem_pct active_buy_pct ob_imbalance_pct '
          'cum_multiple pulse_5m_multiple direction_score signal_label').split()


@contextmanager
def connect():
    PATH.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(PATH,timeout=8)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    with connect() as con:
        con.executescript('''
        PRAGMA journal_mode=WAL;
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
        if 'previous_date' not in {r[1] for r in con.execute('PRAGMA table_info(t1_share_checks)')}:
            con.execute('ALTER TABLE t1_share_checks ADD COLUMN previous_date TEXT')
        if 'pulse_5m_multiple' not in {r[1] for r in con.execute('PRAGMA table_info(intraday_alerts)')}:
            con.execute('ALTER TABLE intraday_alerts ADD COLUMN pulse_5m_multiple REAL')


def save_base(bases,date):
    with connect() as con:
        con.executemany('REPLACE INTO baseline_5m VALUES(?,?,?,?,?,?)',
            [(code,slot,*values,date) for code,base in bases.items() for slot,values in base.items()])


def load_base(date):
    bases = {}
    with connect() as con:
        for r in con.execute('SELECT * FROM baseline_5m WHERE updated_date=?',(date,)):
            if (r[1] in SLOTS and valid_amount(r[2]) and valid_amount(r[3])
                    and type(r[4]) is int and 1<=r[4]<=20):
                bases.setdefault(r[0],{})[r[1]] = tuple(r[2:5])
    return bases


def record(date,hm,rows,groups):
    def allowed(r):
        return r.get('official',True) and not r.get('stale',False)

    with connect() as con:
        con.execute('BEGIN IMMEDIATE')
        con.executemany('REPLACE INTO intraday_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            [(date,r.get('quote_time') or hm,*(r.get(k) for k in FIELDS)) for r in rows if r.get('price') and allowed(r)])
        for scope,items in [('index',groups),('etf',rows)]:
            for r in items:
                if not allowed(r) or r['signal_label'] not in ALERTS or r.get('is_control'):
                    continue
                trigger = r.get('quote_time') or hm
                since = (datetime.fromisoformat(date+'T'+trigger)-timedelta(minutes=5)).strftime('%H:%M:%S')
                key = (date,scope,r['code'],r['signal_label'])
                if con.execute('''SELECT 1 FROM intraday_alerts WHERE trade_date=? AND scope_type=?
                    AND scope_key=? AND signal_label=? AND trigger_time>?''',(*key,since)).fetchone():
                    continue
                con.execute('''INSERT INTO intraday_alerts(
                    trade_date,trigger_time,scope_type,scope_key,signal_label,cum_multiple,
                    excess_amt_yi,iopv_prem_pct,direction_score,summary,pulse_5m_multiple)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                    (date,trigger,*key[1:],r['cum_multiple'],r['excess_amt_yi'],r['iopv_prem_pct'],
                     r['direction_score'],r['summary'],r.get('pulse_5m_multiple')))


def alerts():
    with connect() as con:
        return [dict(r) for r in con.execute('SELECT * FROM intraday_alerts ORDER BY id DESC LIMIT 30')]


def premiums(date):
    with connect() as con:
        return [dict(r) for r in con.execute('''SELECT code,ts_hm,cum_amt,iopv_prem_pct
          FROM intraday_snapshots WHERE trade_date=? AND iopv_prem_pct IS NOT NULL ORDER BY ts_hm''',(date,))]


def save_shares(items,stamp):
    with connect() as con:
        con.executemany('REPLACE INTO t1_share_checks VALUES(?,?,?,?,?,?,?)',
            [(r['trade_date'],r['code'],r['shares'],r['delta_shares'],r['est_flow_yi'],stamp,r['previous_date']) for r in items])


def latest_shares():
    with connect() as con:
        return [dict(r) for r in con.execute('''SELECT * FROM t1_share_checks
            WHERE fetched_at=(SELECT MAX(fetched_at) FROM t1_share_checks)
            ORDER BY code''')]


def snapshots_for_date(date):
    with connect() as con:
        return [dict(r) for r in con.execute('''SELECT * FROM intraday_snapshots
            WHERE trade_date=? ORDER BY ts_hm ASC, code ASC''',(date,))]


def alerts_for_date(date):
    with connect() as con:
        return [dict(r) for r in con.execute('''SELECT * FROM intraday_alerts
            WHERE trade_date=? ORDER BY trigger_time ASC, id ASC''',(date,))]


def shares_for_date(date):
    with connect() as con:
        return [dict(r) for r in con.execute('''SELECT * FROM t1_share_checks
            WHERE trade_date=? ORDER BY code ASC''',(date,))]


def save_summary(item):
    payload = json.dumps(item,ensure_ascii=False,allow_nan=False)
    comp = item.get('completeness')
    comp_status = comp.get('status') if isinstance(comp,dict) else str(comp or '')
    with connect() as con:
        con.execute('''REPLACE INTO daily_summaries(
            trade_date,generated_at,is_final,completeness,headline,payload_json,t1_verified_at)
            VALUES(?,?,?,?,?,?,?)''',
            (item['trade_date'],item.get('generated_at'),int(bool(item.get('is_final'))),
             comp_status,item.get('headline',''),payload,item.get('t1_verified_at')))


def load_summary(date=None):
    with connect() as con:
        if date:
            row = con.execute('SELECT payload_json FROM daily_summaries WHERE trade_date=?',(date,)).fetchone()
        else:
            row = con.execute('SELECT payload_json FROM daily_summaries ORDER BY trade_date DESC LIMIT 1').fetchone()
        if not row:
            return None
        try:
            return json.loads(row['payload_json'])
        except ValueError:
            return None


def list_summaries(limit=30):
    with connect() as con:
        rows = con.execute('''SELECT trade_date,generated_at,is_final,completeness,headline,t1_verified_at
            FROM daily_summaries ORDER BY trade_date DESC LIMIT ?''',(limit,)).fetchall()
        return [dict(r,is_final=bool(r['is_final'])) for r in rows]
