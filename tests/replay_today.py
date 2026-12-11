"""Code-path test: replay today's real 1-minute session minute-by-minute (fake clock, bars truncated to the
fake time, no lookahead) through every stock/option agent + benchmarks, on a scratch database."""
import os, sys, datetime as dt, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DBF = os.path.join(tempfile.mkdtemp(), "replay.sqlite")
os.environ["DESK_DB"] = DBF
import pandas as pd
from desk import config, data, agent_base, strat_stocks, strat_options, engine, db
from desk.broker import Account
import desk.strat_crypto

ET = config.ET
day = dt.date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else config.now_et().date()
CLOCK = [None]
real_now = config.now_et
def fake_now():
    return CLOCK[0] if CLOCK[0] else real_now()
for m in (config, data, agent_base, strat_stocks, strat_options, engine, desk.strat_crypto):
    if hasattr(m, "now_et"):
        m.now_et = fake_now

con = db.connect()
agents = [a for a in engine.all_agents() if a.asset_class != "crypto"]
engine.register(con, agents)
ctx = engine.Ctx(con, agents)
CLOCK[0] = dt.datetime.combine(day, dt.time(9, 0), ET)
ctx.stock.refresh_daily()
CLOCK[0] = None
ctx.stock.refresh_intraday(min_gap=0)
full = {k: v for k, v in ctx.stock.intra.items()}
ctx.stock.refresh_intraday = lambda *a, **k: None
for a in agents:
    a.bind(Account(con, a.name), ctx)
errs = 0
t = dt.datetime.combine(day, dt.time(9, 31), ET)
end = dt.datetime.combine(day, config.session_close(day), ET)
while t < end:
    CLOCK[0] = t
    for k, v in full.items():
        sub = v[v.index < t - pd.Timedelta(minutes=0)]
        ctx.stock.intra[k] = sub[sub.index <= t - pd.Timedelta(minutes=1)]
        if len(sub):
            ctx.stock.last[k] = (float(sub.close.iloc[-1]), t)
    for a in agents:
        try:
            a.step()
        except Exception as e:
            import traceback; errs += 1
            if errs < 15:
                print("ERR", a.name, t, e, traceback.format_exc()[-600:])
    t += dt.timedelta(minutes=1)
CLOCK[0] = end + dt.timedelta(minutes=1)
print(f"\nREPLAY {day}: errors={errs}")
rows = []
for a in agents:
    n = con.execute("SELECT COUNT(*) FROM trades WHERE agent=?", (a.name,)).fetchone()[0]
    rows.append((a.name, round(a.equity(), 2), n, len(a.acct.positions)))
for r in sorted(rows, key=lambda r: -r[1]):
    print(f"{r[0]:32s} equity={r[1]:9.2f} trades={r[2]:3d} open_pos={r[3]}")
print("\nsample trades:")
for r in con.execute("SELECT ts,agent,symbol,side,qty,price,fee,realized_pnl,reason FROM trades ORDER BY id LIMIT 400"):
    if r["agent"].startswith("O") or r["id"] if False else True:
        pass
for r in con.execute("SELECT ts,agent,symbol,side,round(qty,3) q,round(price,2) p,fee,round(realized_pnl,2) pnl,reason FROM trades WHERE agent LIKE 'O%' ORDER BY id"):
    print(dict(r))
print("db:", DBF)
