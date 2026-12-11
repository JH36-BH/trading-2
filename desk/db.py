import sqlite3, json, time
from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(name TEXT PRIMARY KEY, asset_class TEXT, strategy TEXT, instruments TEXT,
  start_capital REAL, cash REAL, state_json TEXT, started_ts TEXT, is_benchmark INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS positions(agent TEXT, symbol TEXT, qty REAL, avg_price REAL, multiplier REAL,
  asset_type TEXT, meta_json TEXT, opened_ts TEXT, PRIMARY KEY(agent, symbol));
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, agent TEXT, symbol TEXT, side TEXT,
  qty REAL, price REAL, fee REAL, notional REAL, realized_pnl REAL, closing INTEGER, reason TEXT, ref_price REAL);
CREATE TABLE IF NOT EXISTS equity(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, date TEXT, agent TEXT,
  equity REAL, cash REAL, kind TEXT);
CREATE INDEX IF NOT EXISTS ix_eq ON equity(agent, date, kind);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, agent TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


def connect():
    con = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def kv_get(con, k, default=None):
    r = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def kv_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, json.dumps(v)))
