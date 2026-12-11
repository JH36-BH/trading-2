"""Main event loop. One process runs every agent; state lives in SQLite so restarts resume cleanly."""
import json, time, logging, traceback, datetime as dt, os, fcntl, sys
from logging.handlers import RotatingFileHandler
from .config import (now_et, ET, START_CAPITAL, STOCK_START, CRYPTO_START, END, market_open_now, is_trading_day,
                     session_close, CRYPTO_COINS, last_closed_session, uptime_sec, CRYPTO_TAKER_FEE, LOG_DIR, ROOT, BENCHMARKS)
from . import db
from .broker import Account
from .data import CryptoData, StockData, OptionData
from .agent_base import Agent, StockAgentMixin
from .strat_stocks import STOCK_AGENTS
from .strat_options import OPTION_AGENTS
from .strat_crypto import CRYPTO_AGENTS

log = logging.getLogger("engine")


class Benchmark(StockAgentMixin, Agent):
    asset_class = "benchmark"

    def __init__(self, name, sym):
        super().__init__()
        self.name, self.sym = name, sym
        self.strategy = f"Buy-and-hold $3,000 of {sym} from the first live price after the Dec 11 open"
        self.instruments = [sym]

    def step(self):
        if not self.state.get("bought") and market_open_now():
            if self.trade_stock(self.sym, self.acct.cash / self.ctx.stock.price(self.sym), "benchmark buy & hold"):
                self.state["bought"] = now_et().isoformat()


def all_agents():
    ags = [c() for c in STOCK_AGENTS + OPTION_AGENTS + CRYPTO_AGENTS]
    ags += [Benchmark(n, s) for n, s in BENCHMARKS.items()]
    return ags


class Ctx:
    def __init__(self, con, agents):
        self.con = con
        uni = set(["NVDA", "AMD", "SPY", "QQQ", "^VIX"])
        for a in agents:
            if a.asset_class in ("stock", "benchmark"):
                uni |= set(a.instruments)
            if a.asset_class == "option":
                uni.add(a.und)
        self.stock = StockData(sorted(uni))
        self.crypto = CryptoData(CRYPTO_COINS)
        self.opts = OptionData(self.stock)
        self.crypto_fee = CRYPTO_TAKER_FEE

    def event(self, level, agent, msg):
        self.con.execute("INSERT INTO events(ts,level,agent,msg) VALUES(?,?,?,?)",
                         (now_et().isoformat(timespec="seconds"), level, agent, msg[:500]))
        (log.warning if level != "INFO" else log.info)("[%s] %s", agent, msg)

    def mark(self, p):
        try:
            if p.atype == "stock":
                px = self.stock.price(p.symbol)
                if px is None:
                    d = self.stock.daily.get(p.symbol)
                    px = float(d.close.iloc[-1]) if d is not None and len(d) else p.avg
                return px
            if p.atype == "crypto":
                t = self.crypto.ticker(p.symbol.split("-")[0])
                return (t["bid"] + t["ask"]) / 2 if t else p.avg
            if p.atype == "option":
                m = p.meta
                exp = dt.date.fromisoformat(m["expiry"])
                S = self.stock.price(m["und"])
                if S is None:
                    return p.avg
                if now_et() >= dt.datetime.combine(exp, session_close(exp), ET):
                    return max(0.0, S - m["strike"]) if m["cp"] == "C" else max(0.0, m["strike"] - S)
                q = self.opts.quote(m["und"], exp, m["cp"], m["strike"])
                return q["mid"] if q else p.avg
        except Exception as e:
            log.warning("mark %s failed: %s", p.symbol, e)
        return p.avg


def register(con, agents):
    for a in agents:
        r = con.execute("SELECT name FROM agents WHERE name=?", (a.name,)).fetchone()
        if not r:
            con.execute("INSERT INTO agents(name,asset_class,strategy,instruments,start_capital,cash,state_json,started_ts,is_benchmark)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (a.name, a.asset_class, a.strategy, ", ".join(a.instruments), START_CAPITAL, START_CAPITAL, "{}",
                         (CRYPTO_START if a.asset_class == "crypto" else STOCK_START).isoformat(),
                         1 if a.asset_class == "benchmark" else 0))
        else:
            con.execute("UPDATE agents SET strategy=?, instruments=?, asset_class=? WHERE name=?",
                        (a.strategy, ", ".join(a.instruments), a.asset_class, a.name))
        st = con.execute("SELECT state_json FROM agents WHERE name=?", (a.name,)).fetchone()[0]
        a.state = json.loads(st or "{}")


def snapshot(con, ctx, agents, kind="snap", date=None):
    ts = now_et().isoformat(timespec="seconds")
    date = date or now_et().date().isoformat()
    for a in agents:
        try:
            eq = a.equity()
            con.execute("INSERT INTO equity(ts,date,agent,equity,cash,kind) VALUES(?,?,?,?,?,?)",
                        (ts, date, a.name, eq, a.acct.cash, kind))
        except Exception as e:
            log.warning("snapshot %s: %s", a.name, e)


def make_report(con, date, final=False):
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("report", os.path.join(ROOT, "report.py"))
        rep = importlib.util.module_from_spec(spec); spec.loader.exec_module(rep)
        rep.write(con, date.isoformat(), final=False)
        if final:
            rep.write(con, date.isoformat(), final=True)
        log.info("report written for %s", date)
    except Exception as e:
        log.error("report failed: %s\n%s", e, traceback.format_exc())


def active(a, t):
    if t >= END:
        return False
    if a.asset_class == "crypto":
        return t >= CRYPTO_START
    return t >= STOCK_START - dt.timedelta(minutes=1) and market_open_now(t)


def run(once=False, max_loops=None, max_seconds=None, after_loop=None):
    """Trade loop. Restarts resume from SQLite.

    max_seconds / after_loop are used by the GitHub Actions supervisor so a
    session can exit cleanly and hand off before the 6-hour job limit.
    Strategies, fills, and state writes are unchanged.
    """
    started = time.time()
    os.makedirs(LOG_DIR, exist_ok=True)
    h = RotatingFileHandler(os.path.join(LOG_DIR, "engine.log"), maxBytes=20_000_000, backupCount=5)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger(); root.setLevel(logging.INFO)
    if not any(isinstance(x, RotatingFileHandler) for x in root.handlers):
        root.addHandler(h)
    if os.environ.get("DESK_LOG_STDOUT") == "1" or sys.stdout.isatty() or once:
        if not any(isinstance(x, logging.StreamHandler) and not isinstance(x, RotatingFileHandler) for x in root.handlers):
            root.addHandler(logging.StreamHandler())
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    lock_path = os.environ.get("DESK_LOCK") or os.path.join(ROOT, "state", "engine.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lockf = open(lock_path, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("engine already running (lock held)"); return None
    # pid file is a box leftover; Actions sets DESK_LOCK and does not need it
    if not os.environ.get("DESK_LOCK"):
        with open(os.path.join(ROOT, "state", "engine.pid"), "w") as f:
            f.write(str(os.getpid()))

    con = db.connect()
    agents = all_agents()
    register(con, agents)
    ctx = Ctx(con, agents)
    for a in agents:
        a.bind(Account(con, a.name), ctx)
    ctx.event("INFO", "engine", f"engine start pid={os.getpid()} agents={len(agents)}")
    ctx.stock.refresh_daily()
    ctx.stock.refresh_intraday(min_gap=0)   # warm-up / marks
    last_snap = 0
    loops = 0
    while True:
        t0 = time.time()
        t = now_et()
        try:
            if is_trading_day(t.date()):
                if t.time() >= dt.time(9, 20) and ctx.stock.daily_day != t.date():
                    ctx.stock.refresh_daily()
                if market_open_now(t) or (dt.time(9, 25) <= t.time() < dt.time(9, 30)):
                    ctx.stock.refresh_intraday()
            for a in agents:
                if not active(a, t):
                    continue
                try:
                    a.step()
                except Exception as e:
                    ctx.event("ERROR", a.name, f"step error: {e} | {traceback.format_exc()[-400:]}")
                con.execute("UPDATE agents SET state_json=? WHERE name=?", (json.dumps(a.state, default=str), a.name))
            # end-of-day mark: once per trading session, right after its close. If the box was asleep through the
            # close, it is recorded on wake (stock marks = that session's closing prices; crypto = price at wake).
            sess = last_closed_session(t)
            if sess and sess >= STOCK_START.date() and sess <= END.date() and db.kv_get(con, "eod_done") != sess.isoformat():
                ctx.stock.refresh_intraday(min_gap=0)
                snapshot(con, ctx, agents, kind="eod", date=sess.isoformat())
                db.kv_set(con, "eod_done", sess.isoformat())
                late = (t - dt.datetime.combine(sess, session_close(sess), ET)).total_seconds() / 60
                ctx.event("INFO" if late < 15 else "WARNING", "engine",
                          f"EOD marks recorded for {sess} ({late:.0f} min after close)")
            # EOD report (in-engine as well as cron, since cron cannot fire while the box is asleep)
            if sess and sess >= STOCK_START.date() and sess <= END.date() and db.kv_get(con, "eod_done") == sess.isoformat() \
                    and db.kv_get(con, "report_done") != sess.isoformat() and \
                    (t >= dt.datetime.combine(sess, session_close(sess), ET) + dt.timedelta(minutes=20) or t.date() != sess):
                make_report(con, sess, final=(sess == END.date()))
                db.kv_set(con, "report_done", sess.isoformat())
            if time.time() - last_snap > 300:
                snapshot(con, ctx, agents)
                last_snap = time.time()
            db.kv_set(con, "heartbeat", {"ts": now_et().isoformat(timespec="seconds"), "pid": os.getpid(), "uptime": uptime_sec(),
                                         "loop_sec": round(time.time() - t0, 1),
                                         "data_errors": {"stock": ctx.stock.errors, "crypto": ctx.crypto.errors,
                                                         "options": ctx.opts.errors},
                                         "option_chain_lag_sec": {k: (round(v) if v is not None else None) for k, v in ctx.opts.lag.items()}})
        except Exception as e:
            log.error("loop error: %s\n%s", e, traceback.format_exc())
        # Persistence runs outside the trading try-block so a failed state
        # push aborts the session instead of trading on uncommitted state.
        if after_loop is not None:
            after_loop(con, ctx, agents)
        loops += 1
        if once or (max_loops and loops >= max_loops):
            break
        if max_seconds is not None and (time.time() - started) >= max_seconds:
            log.info("session time limit reached (%.0fs); exiting for handoff", max_seconds)
            break
        if t >= END + dt.timedelta(hours=1):
            if os.environ.get("DESK_EXIT_AFTER_END") == "1":
                log.info("competition window over; exiting")
                break
            # box mode: keep process alive but idle (final marks preserved)
            time.sleep(600); continue
        time.sleep(max(5, 60 - (time.time() - t0)))
    return agents, ctx, con
