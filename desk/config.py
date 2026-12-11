"""Global configuration for the paper-trading desk."""
import datetime as dt
from zoneinfo import ZoneInfo
import os

ET = ZoneInfo("America/New_York")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("DESK_DB", os.path.join(ROOT, "state", "desk.sqlite"))
LOG_DIR = os.path.join(ROOT, "logs")
REPORT_DIR = os.path.join(ROOT, "reports")

START_CAPITAL = 3000.0
# Competition window
STOCK_START = dt.datetime(2026, 12, 11, 9, 30, tzinfo=ET)
CRYPTO_START = dt.datetime(2026, 12, 10, 20, 0, tzinfo=ET)   # crypto starts at launch
END = dt.datetime(2027, 1, 8, 16, 0, tzinfo=ET)

# NYSE calendar for the window
HOLIDAYS = {dt.date(2026, 12, 25), dt.date(2027, 1, 1)}
EARLY_CLOSE = {dt.date(2026, 12, 24): dt.time(13, 0)}
REG_OPEN = dt.time(9, 30)
REG_CLOSE = dt.time(16, 0)

# Fill / cost model
STOCK_SLIPPAGE_BPS = 3.0        # per side, on top of last trade price (covers half-spread + impact)
STOCK_COMMISSION = 0.0
OPTION_FEE_PER_CONTRACT = 0.65
OPTION_EXTRA_SLIP = 0.01        # $ per share beyond the quoted half-spread
CRYPTO_TAKER_FEE = 0.0025       # 0.25% per side (Kraken/Binance.US-style retail tier), plus real bid/ask
CRYPTO_EXTRA_SLIP_BPS = 1.0
RISK_FREE = 0.04

CRYPTO_COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK", "LTC", "DOT"]

BENCHMARKS = {"BENCH_NVDA_HOLD": "NVDA", "BENCH_AMD_HOLD": "AMD"}


def now_et():
    return dt.datetime.now(ET)


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def session_close(d: dt.date) -> dt.time:
    return EARLY_CLOSE.get(d, REG_CLOSE)


def market_open_now(t: dt.datetime | None = None) -> bool:
    t = t or now_et()
    if not is_trading_day(t.date()):
        return False
    return dt.datetime.combine(t.date(), REG_OPEN, ET) <= t < dt.datetime.combine(t.date(), session_close(t.date()), ET)


def minutes_to_close(t: dt.datetime | None = None) -> float:
    t = t or now_et()
    c = dt.datetime.combine(t.date(), session_close(t.date()), ET)
    return (c - t).total_seconds() / 60.0


def minutes_since_open(t: dt.datetime | None = None) -> float:
    t = t or now_et()
    o = dt.datetime.combine(t.date(), REG_OPEN, ET)
    return (t - o).total_seconds() / 60.0


def last_closed_session(t: dt.datetime | None = None):
    """Most recent trading date whose close (+1 min) has passed."""
    t = t or now_et()
    d = t.date()
    for _ in range(10):
        if is_trading_day(d) and t >= dt.datetime.combine(d, session_close(d), ET) + dt.timedelta(minutes=1):
            return d
        d -= dt.timedelta(days=1)
        t = max(t, dt.datetime.combine(d, dt.time(23, 59), ET))
    return None


def uptime_sec():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except Exception:
        return None
