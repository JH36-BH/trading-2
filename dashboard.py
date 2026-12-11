#!/usr/bin/env python3
"""Machine-readable leaderboard refreshed while the engine runs.

Writes docs/dashboard.json. Equity is the latest stored mark (5-minute
snapshots plus end-of-day marks). Curves are downsampled to 15-minute points.
"""
import os, sys, json, datetime as dt
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
from desk import db
from desk.config import START_CAPITAL, now_et, ET

REPO = os.environ.get("GITHUB_REPOSITORY", "JH36-BH/trading-2")


def _floor_15(ts: str) -> str:
    t = dt.datetime.fromisoformat(ts)
    return t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0).isoformat(timespec="minutes")


def _agent_row(con, a, today: str):
    name = a["name"]
    latest = con.execute(
        "SELECT equity, ts FROM equity WHERE agent=? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    equity = float(latest["equity"]) if latest else START_CAPITAL
    prev = con.execute(
        "SELECT equity FROM equity WHERE agent=? AND date<? ORDER BY id DESC LIMIT 1",
        (name, today)).fetchone()
    base = float(prev["equity"]) if prev else START_CAPITAL
    eqs = [r[0] for r in con.execute("SELECT equity FROM equity WHERE agent=? ORDER BY id", (name,))]
    curve = np.array([START_CAPITAL] + eqs, dtype=float)
    peak = np.maximum.accumulate(curve)
    mdd = float(((curve - peak) / np.maximum(peak, 1e-9)).min() * 100.0)
    end_ts = f"{today}T23:59:59"
    t = con.execute(
        "SELECT COUNT(*), SUM(closing), SUM(CASE WHEN closing=1 AND realized_pnl>0 THEN 1 ELSE 0 END) "
        "FROM trades WHERE agent=? AND ts<=?", (name, end_ts)).fetchone()
    n, closes, wins = t[0] or 0, t[1] or 0, t[2] or 0
    pos = con.execute(
        "SELECT symbol, qty, avg_price, asset_type, meta_json FROM positions WHERE agent=? ORDER BY symbol",
        (name,)).fetchall()
    trades = con.execute(
        "SELECT id, ts, symbol, side, qty, price, fee, notional, realized_pnl, reason "
        "FROM trades WHERE agent=? ORDER BY id DESC LIMIT 20", (name,)).fetchall()
    buckets = {}
    for r in con.execute("SELECT ts, equity FROM equity WHERE agent=? ORDER BY id", (name,)):
        buckets[_floor_15(r["ts"])] = round(float(r["equity"]), 2)
    return {
        "name": name,
        "class": a["asset_class"],
        "strategy": a["strategy"],
        "is_benchmark": bool(a["is_benchmark"]),
        "cash": round(float(a["cash"]), 2),
        "equity": round(equity, 2),
        "total_pct": round((equity / START_CAPITAL - 1) * 100, 4),
        "total_pnl_usd": round(equity - START_CAPITAL, 2),
        "today_pct": round((equity / base - 1) * 100, 4),
        "trades": int(n),
        "win_rate_pct": round(wins / closes * 100, 1) if closes else None,
        "max_drawdown_pct": round(mdd, 4),
        "open_positions": [
            {"symbol": p["symbol"], "qty": p["qty"], "avg_price": p["avg_price"],
             "asset_type": p["asset_type"], "meta": json.loads(p["meta_json"] or "{}")}
            for p in pos
        ],
        "last_20_trades": [
            {"id": tr["id"], "ts": tr["ts"], "symbol": tr["symbol"], "side": tr["side"],
             "qty": tr["qty"], "price": tr["price"], "fee": tr["fee"], "notional": tr["notional"],
             "realized_pnl": tr["realized_pnl"], "reason": tr["reason"]}
            for tr in reversed(trades)
        ],
        "equity_curve": [{"t": k, "equity": v} for k, v in buckets.items()],
        "equity_as_of": latest["ts"] if latest else None,
    }


def build(con):
    today = now_et().date().isoformat()
    agents = [_agent_row(con, a, today) for a in con.execute("SELECT * FROM agents ORDER BY name")]
    bench = {r["name"]: r for r in agents if r["is_benchmark"]}
    hb = db.kv_get(con, "heartbeat") or {}
    age = None
    status = "down"
    if hb.get("ts"):
        hb_ts = dt.datetime.fromisoformat(hb["ts"])
        if hb_ts.tzinfo is None:
            hb_ts = hb_ts.replace(tzinfo=ET)
        age = round((now_et() - hb_ts).total_seconds(), 1)
        status = "ok" if age < 180 else ("stale" if age < 900 else "down")
    return {
        "last_updated": now_et().isoformat(timespec="seconds"),
        "paper_only": True,
        "repo": REPO,
        "competition": {
            "crypto_from": "2026-12-10T20:00:00-05:00",
            "stocks_options_from": "2026-12-11T09:30:00-05:00",
            "through_close": "2027-01-08T16:00:00-05:00",
            "timezone": "America/New_York",
            "closed_dates": ["2026-12-25", "2027-01-01"],
            "early_close": {"2026-12-24": "13:00"},
        },
        "engine": {
            "status": status,
            "last_heartbeat": hb.get("ts"),
            "heartbeat_age_sec": age,
            "data_errors": hb.get("data_errors") or {"stock": None, "crypto": None, "options": None},
            "option_chain_lag_sec": hb.get("option_chain_lag_sec") or {},
            "loop_sec": hb.get("loop_sec"),
            "run_id": hb.get("run_id"),
            "run_url": hb.get("run_url"),
        },
        "benchmarks": bench,
        "agents": agents,
    }


def write(con, path=None):
    root = os.path.dirname(os.path.abspath(__file__))
    path = path or os.path.join(root, "docs", "dashboard.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = build(con)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2, default=str)
        f.write("\n")
    os.replace(tmp, path)
    return path


if __name__ == "__main__":
    con = db.connect()
    print(write(con))
