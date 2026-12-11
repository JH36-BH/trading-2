import math, logging, datetime as dt
from .broker import stock_fill_price, crypto_fill, option_fill
from .data import occ_symbol
from .config import now_et, market_open_now, minutes_to_close, ET

log = logging.getLogger("agent")


class Agent:
    name = ""
    asset_class = ""      # stock | option | crypto | benchmark
    strategy = ""
    instruments = []

    def __init__(self):
        self.state = {}
        self.acct = None
        self.ctx = None

    # ---------------------------------------------------------------- framework hooks
    def bind(self, acct, ctx):
        self.acct, self.ctx = acct, ctx

    def step(self):
        raise NotImplementedError

    def note(self, msg, level="INFO"):
        self.ctx.event(level, self.name, msg)

    # ---------------------------------------------------------------- marks
    def mark(self, p):
        return self.ctx.mark(p)

    def equity(self):
        return self.acct.cash + sum(p.qty * self.mark(p) * p.mult for p in self.acct.positions.values())

    def qty(self, sym):
        p = self.acct.positions.get(sym)
        return p.qty if p else 0.0

    def holdings(self):
        return {s: p for s, p in self.acct.positions.items()}

    # ---------------------------------------------------------------- stocks / ETFs (cash account, long-only)
    def stock_ok(self, sym):
        if not market_open_now():
            return False
        age = self.ctx.stock.price_age_sec(sym)
        return age is not None and age < 300 and self.ctx.stock.price(sym)

    def trade_stock(self, sym, qty, reason):
        if abs(qty) < 1e-3 or not self.stock_ok(sym):
            return False
        last = self.ctx.stock.price(sym)
        px = stock_fill_price(last, 1 if qty > 0 else -1)
        if qty > 0:
            qty = min(qty, max(0.0, self.acct.cash) / px * 0.999)
            qty = math.floor(qty * 1000) / 1000
            if qty < 1e-3:
                return False
        else:
            qty = -min(-qty, self.qty(sym))
            if qty > -1e-9:
                return False
        self.acct.fill(sym, qty, px, 0.0, "stock", 1.0, None, reason, ref_price=last)
        return True

    def target_stock(self, sym, dollars, reason, tol=0.05):
        """Move position to ~$dollars (>=0)."""
        last = self.ctx.stock.price(sym)
        if not last:
            return False
        cur = self.qty(sym) * last
        diff = dollars - cur
        if dollars <= 0 and self.qty(sym) > 0:
            return self.trade_stock(sym, -self.qty(sym), reason)
        if abs(diff) < max(tol * max(dollars, 1), 25):
            return False
        return self.trade_stock(sym, diff / last, reason)

    def flat_stock(self, sym, reason):
        if self.qty(sym) > 0:
            return self.trade_stock(sym, -self.qty(sym), reason)
        return False

    # ---------------------------------------------------------------- crypto (spot, long-only)
    def trade_crypto(self, coin, qty, reason):
        sym = f"{coin}-USD"
        t = self.ctx.crypto.ticker(coin, max_age=5)
        if not t:
            return False
        side = 1 if qty > 0 else -1
        px, fee = crypto_fill(t["bid"], t["ask"], side, qty)
        if qty > 0:
            qty = min(qty, max(0.0, self.acct.cash) / (px * (1 + 0.003)))
            if qty * px < 10:
                return False
            fee = qty * px * self.ctx.crypto_fee
        else:
            qty = -min(-qty, self.qty(sym))
            if -qty * px < 1:
                return False
            fee = -qty * px * self.ctx.crypto_fee
        self.acct.fill(sym, qty, px, fee, "crypto", 1.0, None, reason, ref_price=(t["bid"] + t["ask"]) / 2)
        return True

    def target_crypto(self, coin, dollars, reason, tol=0.1):
        sym = f"{coin}-USD"
        t = self.ctx.crypto.ticker(coin)
        if not t:
            return False
        mid = (t["bid"] + t["ask"]) / 2
        cur = self.qty(sym) * mid
        if dollars <= 0:
            return self.trade_crypto(coin, -self.qty(sym), reason) if self.qty(sym) > 0 else False
        diff = dollars - cur
        if abs(diff) < max(tol * dollars, 20):
            return False
        return self.trade_crypto(coin, diff / mid, reason)

    # ---------------------------------------------------------------- options (long premium / defined-risk, day trades)
    def option_quote(self, und, expiry, cp, strike):
        return self.ctx.opts.quote(und, expiry, cp, strike)

    def pick_strike(self, und, expiry, cp, target_delta=0.5):
        strikes = self.ctx.opts.strikes(und, expiry)
        S = self.ctx.stock.price(und)
        if not strikes or not S:
            return None
        cands = [k for k in strikes if abs(k - S) / S < 0.05]
        best, bd = None, 9
        for k in cands:
            q = self.option_quote(und, expiry, cp, k)
            if not q:
                continue
            d = abs(abs(q["delta"]) - target_delta)
            if d < bd:
                best, bd = k, d
        return best

    def trade_option(self, und, expiry, cp, strike, contracts, reason):
        """contracts>0 buy-to-open/close, <0 sell. Returns fill price or None."""
        if not market_open_now() or contracts == 0:
            return None
        age = self.ctx.stock.price_age_sec(und)
        if age is None or age > 300:
            return None
        q = self.option_quote(und, expiry, cp, strike)
        if not q:
            return None
        sym = occ_symbol(und, expiry, cp, strike)
        px, fee = option_fill(q, 1 if contracts > 0 else -1, contracts)
        if contracts > 0 and self.qty(sym) >= 0:
            afford = int((self.acct.cash - 1) // (px * 100 + 0.65)) if px > 0 else 0
            contracts = min(contracts, afford)
            if contracts <= 0:
                return None
            fee = 0.65 * contracts
        meta = {"und": und, "expiry": expiry.isoformat(), "cp": cp, "strike": strike}
        self.acct.fill(sym, contracts, px, fee, "option", 100.0, meta, reason, ref_price=q["mid"])
        return px

    def close_option_symbol(self, sym, reason):
        p = self.acct.positions.get(sym)
        if not p or p.atype != "option":
            return False
        m = p.meta
        return self.trade_option(m["und"], dt.date.fromisoformat(m["expiry"]), m["cp"], m["strike"], -int(p.qty), reason) is not None

    def option_positions(self):
        return [p for p in self.acct.positions.values() if p.atype == "option"]

    def flat_all(self, reason):
        for s, p in list(self.acct.positions.items()):
            if p.atype == "stock":
                self.flat_stock(s, reason)
            elif p.atype == "crypto":
                self.trade_crypto(s.split("-")[0], -p.qty, reason)
        # close shorts first? close longs last so cash covers buybacks of short legs
        for p in sorted(self.option_positions(), key=lambda p: p.qty):
            self.close_option_symbol(p.symbol, reason)

    # ---------------------------------------------------------------- helpers
    def mtc(self):
        return minutes_to_close()


class StockAgentMixin:
    """Shared helpers for agents that trade US equities/ETFs/options."""

    def new_bar(self, key, df):
        if df is None or df.empty:
            return False
        ts = str(df.index[-1])
        if self.state.get("bar_" + key) == ts:
            return False
        self.state["bar_" + key] = ts
        return True

    def daily_closes_live(self, sym):
        """Completed daily closes + today's live price as the last point (used near the close)."""
        import pandas as pd
        d = self.ctx.stock.daily.get(sym)
        p = self.ctx.stock.price(sym)
        if d is None or d.empty or p is None:
            return None
        s = d["close"].copy()
        s.loc[pd.Timestamp(now_et().date())] = p
        return s

    def today_key(self):
        return now_et().date().isoformat()

    def once_per_day(self, tag):
        k = f"done_{tag}"
        if self.state.get(k) == self.today_key():
            return False
        self.state[k] = self.today_key()
        return True

    def today_bars(self, sym, tf="1m"):
        df = self.ctx.stock.bars(sym, tf)
        if df is None:
            return None
        return df[df.index.date == now_et().date()]

    def mso(self):
        from .config import minutes_since_open
        return minutes_since_open()
