#!/usr/bin/env python3
"""End-of-day / final leaderboard for the paper-trading desk.

  python report.py --date YYYY-MM-DD [--if-trading-day]
  python report.py --final
"""
import os, sys, json, argparse, datetime as dt
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
from desk import db
from desk.config import (REPORT_DIR, START_CAPITAL, now_et, is_trading_day, END, STOCK_START, BENCHMARKS, ET)


def eod_equity(con, agent, date):
    r = con.execute("SELECT equity FROM equity WHERE agent=? AND date=? AND kind='eod' ORDER BY id DESC LIMIT 1",
                    (agent, date)).fetchone()
    if r:
        return r[0], "eod"
    r = con.execute("SELECT equity FROM equity WHERE agent=? AND date<=? ORDER BY id DESC LIMIT 1", (agent, date)).fetchone()
    return (r[0], "latest-snap") if r else (START_CAPITAL, "start")


def prev_equity(con, agent, date):
    r = con.execute("SELECT equity FROM equity WHERE agent=? AND date<? AND kind='eod' ORDER BY date DESC, id DESC LIMIT 1",
                    (agent, date)).fetchone()
    if r:
        return r[0]
    r = con.execute("SELECT equity FROM equity WHERE agent=? AND date<? ORDER BY id DESC LIMIT 1", (agent, date)).fetchone()
    return r[0] if r else START_CAPITAL


def stats(con, agent, date, eq_now):
    end_ts = f"{date}T23:59:59"
    eqs = [r[0] for r in con.execute("SELECT equity FROM equity WHERE agent=? AND date<=? ORDER BY id", (agent, date))]
    curve = np.array([START_CAPITAL] + eqs + [eq_now])
    peak = np.maximum.accumulate(curve)
    mdd = float(((curve - peak) / peak).min())
    daily = [START_CAPITAL] + [r[0] for r in con.execute(
        "SELECT equity FROM equity WHERE agent=? AND kind='eod' AND date<=? ORDER BY date", (agent, date))]
    if daily[-1] != eq_now:
        daily.append(eq_now)
    rets = np.diff(daily) / np.array(daily[:-1])
    sharpe = float(rets.mean() / rets.std(ddof=1) * np.sqrt(252)) if len(rets) >= 3 and rets.std(ddof=1) > 0 else None
    t = con.execute("SELECT COUNT(*), SUM(closing), SUM(CASE WHEN closing=1 AND realized_pnl>0 THEN 1 ELSE 0 END),"
                    " SUM(fee) FROM trades WHERE agent=? AND ts<=?", (agent, end_ts)).fetchone()
    td = con.execute("SELECT COUNT(*) FROM trades WHERE agent=? AND substr(ts,1,10)=?", (agent, date)).fetchone()[0]
    n, closes, wins, fees = t[0] or 0, t[1] or 0, t[2] or 0, t[3] or 0.0
    return {"max_drawdown_pct": round(mdd * 100, 2), "sharpe_like": None if sharpe is None else round(sharpe, 2),
            "trades_total": n, "trades_today": td, "round_trips": closes,
            "win_rate_pct": round(wins / closes * 100, 1) if closes else None, "fees_paid": round(fees, 2)}


def build(con, date, final=False):
    agents = con.execute("SELECT * FROM agents ORDER BY name").fetchall()
    rows = []
    for a in agents:
        eq, src = eod_equity(con, a["name"], date)
        prev = prev_equity(con, a["name"], date)
        row = {"agent": a["name"], "asset_class": a["asset_class"], "strategy": a["strategy"],
               "instruments": a["instruments"], "is_benchmark": bool(a["is_benchmark"]),
               "equity": round(eq, 2), "mark_source": src,
               "daily_pct": round((eq / prev - 1) * 100, 2), "total_pct": round((eq / START_CAPITAL - 1) * 100, 2),
               "pnl_usd": round(eq - START_CAPITAL, 2)}
        row.update(stats(con, a["name"], date, eq))
        pos = con.execute("SELECT symbol, qty FROM positions WHERE agent=?", (a["name"],)).fetchall()
        row["open_positions"] = [f"{p['symbol']}:{p['qty']:.4g}" for p in pos]
        rows.append(row)
    rows.sort(key=lambda r: -r["equity"])
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    bench = {r["agent"]: r for r in rows if r["is_benchmark"]}
    comp = [r for r in rows if not r["is_benchmark"]]
    bn, ba = bench.get("BENCH_NVDA_HOLD"), bench.get("BENCH_AMD_HOLD")
    for r in comp:
        r["beat_nvda"] = bn is not None and r["total_pct"] > bn["total_pct"]
        r["beat_amd"] = ba is not None and r["total_pct"] > ba["total_pct"]
    best = max(comp, key=lambda r: r["daily_pct"]) if comp else None
    worst = min(comp, key=lambda r: r["daily_pct"]) if comp else None
    issues = []
    for e in con.execute("SELECT ts, level, agent, msg FROM events WHERE substr(ts,1,10)=? AND level!='INFO' ORDER BY id", (date,)):
        issues.append(f"{e['ts']} {e['level']} {e['agent']}: {e['msg'][:160]}")
    hb = db.kv_get(con, "heartbeat")
    if hb:
        age = (now_et() - dt.datetime.fromisoformat(hb["ts"])).total_seconds() / 60
        if age > 10:
            issues.insert(0, f"Engine heartbeat is {age:.0f} min old (engine down, or the box was asleep - no trading while asleep)")
        if any(v for v in hb.get("data_errors", {}).values()):
            issues.append(f"Data fetch errors since engine start (retried): {hb['data_errors']}")
    stale = [r["agent"] for r in rows if r["mark_source"] != "eod"]
    if stale and dt.date.fromisoformat(date) >= STOCK_START.date():
        issues.append(f"No 16:01 EOD mark for {len(stale)} agents; used latest intraday snapshot instead")
    out = {"date": date, "generated_at": now_et().isoformat(timespec="seconds"), "final": final,
           "start_capital": START_CAPITAL, "leaderboard": rows,
           "benchmarks": {k: {"total_pct": v["total_pct"], "equity": v["equity"], "daily_pct": v["daily_pct"]} for k, v in bench.items()},
           "beat_nvda": [r["agent"] for r in comp if r["beat_nvda"]], "beat_amd": [r["agent"] for r in comp if r["beat_amd"]],
           "best_today": best and {"agent": best["agent"], "daily_pct": best["daily_pct"]},
           "worst_today": worst and {"agent": worst["agent"], "daily_pct": worst["daily_pct"]},
           "issues": issues[:60]}
    if final and len(comp) >= 2:
        w, s = comp[0], comp[1]
        out["winner"] = {"agent": w["agent"], "equity": w["equity"], "total_pct": w["total_pct"],
                         "margin_over_2nd_pp": round(w["total_pct"] - s["total_pct"], 2),
                         "margin_over_2nd_usd": round(w["equity"] - s["equity"], 2), "second": s["agent"],
                         "margin_over_nvda_pp": bn and round(w["total_pct"] - bn["total_pct"], 2),
                         "margin_over_nvda_usd": bn and round(w["equity"] - bn["equity"], 2),
                         "margin_over_amd_pp": ba and round(w["total_pct"] - ba["total_pct"], 2),
                         "margin_over_amd_usd": ba and round(w["equity"] - ba["equity"], 2)}
    return out


def fmt(v, suf=""):
    return "n/a" if v is None else f"{v}{suf}"


def to_md(o):
    L = []
    title = "FINAL competition leaderboard" if o["final"] else "End-of-day report"
    L.append(f"# Trading desk - {title} - {o['date']}\n")
    L.append(f"_Paper trading on live market data. Start capital ${o['start_capital']:,.0f} per agent. Generated {o['generated_at']} ET._\n")
    if o.get("winner"):
        w = o["winner"]
        L.append(f"## Winner: {w['agent']}\n")
        L.append(f"- Final equity ${w['equity']:,.2f} ({w['total_pct']:+.2f}%)")
        L.append(f"- Margin over #2 ({w['second']}): {w['margin_over_2nd_pp']:+.2f} pp (${w['margin_over_2nd_usd']:+,.2f})")
        L.append(f"- Margin over NVDA buy-and-hold: {fmt(w['margin_over_nvda_pp'], ' pp')} (${fmt(w['margin_over_nvda_usd'])})")
        L.append(f"- Margin over AMD buy-and-hold: {fmt(w['margin_over_amd_pp'], ' pp')} (${fmt(w['margin_over_amd_usd'])})\n")
    b = o["benchmarks"]
    L.append("## Benchmarks")
    for k, v in b.items():
        L.append(f"- {k}: ${v['equity']:,.2f} | today {v['daily_pct']:+.2f}% | total {v['total_pct']:+.2f}%")
    L.append("")
    if o["best_today"]:
        L.append(f"**Best today:** {o['best_today']['agent']} ({o['best_today']['daily_pct']:+.2f}%)  ")
        L.append(f"**Worst today:** {o['worst_today']['agent']} ({o['worst_today']['daily_pct']:+.2f}%)\n")
    L.append(f"**Beating NVDA hold ({len(o['beat_nvda'])}):** {', '.join(o['beat_nvda']) or 'none'}  ")
    L.append(f"**Beating AMD hold ({len(o['beat_amd'])}):** {', '.join(o['beat_amd']) or 'none'}\n")
    L.append("## Leaderboard\n")
    L.append("| # | Agent | Class | Equity | Today % | Total % | $ P&L | Trades (today) | Win rate | Max DD | Sharpe-like | Beat NVDA | Beat AMD |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|:-:|:-:|")
    for r in o["leaderboard"]:
        bnv = "bench" if r["is_benchmark"] else ("Y" if r.get("beat_nvda") else "-")
        bam = "bench" if r["is_benchmark"] else ("Y" if r.get("beat_amd") else "-")
        L.append(f"| {r['rank']} | {r['agent']} | {r['asset_class']} | ${r['equity']:,.2f} | {r['daily_pct']:+.2f} | "
                 f"{r['total_pct']:+.2f} | {r['pnl_usd']:+,.2f} | {r['trades_total']} ({r['trades_today']}) | "
                 f"{fmt(r['win_rate_pct'], '%')} | {r['max_drawdown_pct']:.2f}% | {fmt(r['sharpe_like'])} | {bnv} | {bam} |")
    L.append("\n_Sharpe-like = mean/stdev of daily EOD returns x sqrt(252); n/a until 3 daily returns exist. "
             "Win rate = profitable closing trades / closing trades. Max DD from 5-min equity snapshots._\n")
    L.append("## Notable issues")
    L.extend([f"- {i}" for i in o["issues"]] or ["- none"])
    L.append("\n## Strategies\n")
    for r in o["leaderboard"]:
        L.append(f"- **{r['agent']}** ({r['asset_class']}; {r['instruments']}): {r['strategy']}"
                 + (f" - open: {', '.join(r['open_positions'])}" if r["open_positions"] else ""))
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date"); ap.add_argument("--final", action="store_true")
    ap.add_argument("--if-trading-day", action="store_true")
    a = ap.parse_args()
    date = a.date or now_et().date().isoformat()
    if a.final:
        date = a.date or min(now_et().date(), END.date()).isoformat()
    if a.if_trading_day and not is_trading_day(dt.date.fromisoformat(date)):
        print(f"{date} is not a trading day; skipping"); return
    con = db.connect()
    print(write(con, date, final=a.final))


def write(con, date, final=False):
    o = build(con, date, final=final)
    os.makedirs(REPORT_DIR, exist_ok=True)
    base = os.path.join(REPORT_DIR, f"FINAL-{date}" if final else date)
    with open(base + ".json", "w") as f:
        json.dump(o, f, indent=2, default=str)
    with open(base + ".md", "w") as f:
        f.write(to_md(o))
    return f"wrote {base}.md and {base}.json"


if __name__ == "__main__":
    main()
