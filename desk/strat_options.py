"""Options day-trading agents. Long premium or defined-risk spreads only; every position is closed by
15 minutes before the close (flat overnight). Contracts are priced off the live underlying (see data.OptionData)."""
import datetime as dt
import numpy as np
from .agent_base import Agent, StockAgentMixin
from . import indicators as ind
from .config import now_et


class OptionAgent(StockAgentMixin, Agent):
    asset_class = "option"
    budget_frac = 0.30
    target, stop = 0.5, -0.35
    max_trades = 2

    def step(self):
        if self.mtc() < 15:
            if self.option_positions():
                self.flat_all("day-trade flat before close")
            return
        if self.option_positions():
            self.manage()
        elif self.trades_today() < self.max_trades and self.mtc() > 45:
            self.entry()

    def trades_today(self):
        return self.state.get("trades", {}).get(self.today_key(), 0)

    def count_trade(self):
        t = self.state.setdefault("trades", {})
        t[self.today_key()] = t.get(self.today_key(), 0) + 1

    def expiry(self, min_days=0):
        return self.ctx.opts.nearest_expiry(self.und, now_et().date() + dt.timedelta(days=min_days))

    def buy(self, cp, delta, min_days, reason):
        ex = self.expiry(min_days)
        if not ex:
            return False
        k = self.pick_strike(self.und, ex, cp, delta)
        if k is None:
            return False
        q = self.option_quote(self.und, ex, cp, k)
        if not q or q["ask"] <= 0.05:
            return False
        n = int(self.equity() * self.budget_frac // (q["ask"] * 100 + 0.65))
        if n < 1:
            return False
        px = self.trade_option(self.und, ex, cp, k, n, reason + f" | {cp}{k} exp {ex} d={q['delta']:.2f} iv={q['iv']:.2f}")
        if px is not None:
            self.count_trade()
            return True
        return False

    def pnl_pct(self):
        cost = val = 0.0
        for p in self.option_positions():
            cost += p.avg * p.qty * 100
            val += self.mark(p) * p.qty * 100
        return (val - cost) / abs(cost) if cost else 0.0

    def manage(self):
        r = self.pnl_pct()
        if r >= self.target:
            self.flat_all(f"target hit {r:+.0%}")
        elif r <= self.stop:
            self.flat_all(f"stop hit {r:+.0%}")
        else:
            self.extra_exit()

    def extra_exit(self):
        pass


# ------------------------------------------------------------------------------------------ O01
class SPY0DTEORB(OptionAgent):
    name = "O01_SPY_0DTE_ORB"
    strategy = "SPY 15-min opening-range breakout -> buy 0DTE ~0.50-delta call (up) / put (down); +50%/-35%, exit if back inside range"
    instruments = ["SPY 0DTE options"]
    und = "SPY"

    def _or(self):
        t = self.today_bars(self.und)
        if t is None or len(t) < 16:
            return None, None
        o = t.iloc[:15]
        return t, (o.high.max(), o.low.min())

    def entry(self):
        if self.mso() > 240:
            return
        t, r = self._or()
        if t is None:
            return
        c = t.close.iloc[-1]
        if c > r[0]:
            self.buy("C", 0.5, 0, f"ORB up {c:.2f}>{r[0]:.2f}")
        elif c < r[1]:
            self.buy("P", 0.5, 0, f"ORB down {c:.2f}<{r[1]:.2f}")

    def extra_exit(self):
        t, r = self._or()
        if t is None:
            return
        mid = (r[0] + r[1]) / 2
        c = t.close.iloc[-1]
        cp = self.option_positions()[0].meta["cp"]
        if (cp == "C" and c < mid) or (cp == "P" and c > mid):
            self.flat_all("underlying back inside opening range")


# ------------------------------------------------------------------------------------------ O02
class QQQEmaVwapOptions(OptionAgent):
    name = "O02_QQQ_EMA_VWAP_Opts"
    strategy = "QQQ 5-min EMA9/21 cross confirmed by VWAP side -> buy ~0.40-delta 1-3DTE call/put; exit on opposite cross, +40%/-30%"
    instruments = ["QQQ short-dated options"]
    und = "QQQ"
    target, stop, max_trades, budget_frac = 0.4, -0.3, 3, 0.25

    def sig(self):
        b = self.ctx.stock.bars(self.und, "5m"); t = self.today_bars(self.und)
        if b is None or len(b) < 30 or t is None or len(t) < 10:
            return None
        f, s = ind.ema(b.close, 9), ind.ema(b.close, 21)
        vw = ind.vwap_intraday(t).iloc[-1]
        c = b.close.iloc[-1]
        up_cross = f.iloc[-1] > s.iloc[-1] and f.iloc[-2] <= s.iloc[-2]
        dn_cross = f.iloc[-1] < s.iloc[-1] and f.iloc[-2] >= s.iloc[-2]
        return up_cross and c > vw, dn_cross and c < vw, f.iloc[-1] > s.iloc[-1]

    def entry(self):
        b = self.ctx.stock.bars(self.und, "5m")
        if not self.new_bar("e", b):
            return
        s = self.sig()
        if not s:
            return
        if s[0]:
            self.buy("C", 0.4, 1, "EMA9 x> EMA21 above VWAP")
        elif s[1]:
            self.buy("P", 0.4, 1, "EMA9 x< EMA21 below VWAP")

    def extra_exit(self):
        s = self.sig()
        if not s:
            return
        cp = self.option_positions()[0].meta["cp"]
        if (cp == "C" and not s[2]) or (cp == "P" and s[2]):
            self.flat_all("EMA regime flipped")


# ------------------------------------------------------------------------------------------ O03
class SPYStraddleSqueeze(OptionAgent):
    name = "O03_SPY_Straddle_Squeeze"
    strategy = "Volatility-expansion bet: when 5-min SPY Bollinger bandwidth is in its bottom 15% (100 bars), buy ATM 1-3DTE straddle; +25%/-20%"
    instruments = ["SPY ATM straddles"]
    und = "SPY"
    target, stop, max_trades, budget_frac = 0.25, -0.2, 1, 0.4

    def entry(self):
        if not (30 <= self.mso() <= 270):
            return
        b = self.ctx.stock.bars(self.und, "5m")
        if b is None or len(b) < 120 or not self.new_bar("e", b):
            return
        m, up, lo = ind.bollinger(b.close)
        bw = ((up - lo) / m).dropna().iloc[-100:]
        pct = (bw < bw.iloc[-1]).mean()
        self.state["bw_pct"] = round(float(pct), 3)
        if pct > 0.15:
            return
        ex = self.expiry(1)
        S = self.ctx.stock.price(self.und)
        strikes = self.ctx.opts.strikes(self.und, ex) if ex else []
        if not strikes or not S:
            return
        k = min(strikes, key=lambda x: abs(x - S))
        qc, qp = self.option_quote(self.und, ex, "C", k), self.option_quote(self.und, ex, "P", k)
        if not qc or not qp:
            return
        n = int(self.equity() * self.budget_frac // ((qc["ask"] + qp["ask"]) * 100 + 1.3))
        if n < 1:
            return
        if self.trade_option(self.und, ex, "C", k, n, f"squeeze bw pct={pct:.2f} straddle call {k}") is not None:
            self.trade_option(self.und, ex, "P", k, n, f"squeeze straddle put {k}")
            self.count_trade()


# ------------------------------------------------------------------------------------------ O04
class IVRPutCreditSpread(OptionAgent):
    name = "O04_IVR_Put_Credit_Spread"
    strategy = "IV-rank gated (VIX 1y rank>30) + 5-min RSI<30: sell 0DTE SPY ~0.25-delta $2-wide put credit spread; 50% take / 2x stop"
    instruments = ["SPY 0DTE put spreads"]
    und = "SPY"
    max_trades = 1

    def ivr(self):
        v = self.ctx.stock.daily.get("^VIX"); p = self.ctx.stock.price("^VIX")
        if v is None or len(v) < 200:
            return None
        lo, hi = v.close.iloc[-252:].min(), v.close.iloc[-252:].max()
        cur = p or v.close.iloc[-1]
        return (cur - lo) / (hi - lo) * 100 if hi > lo else None

    def entry(self):
        if not (30 <= self.mso() <= 300):
            return
        b = self.ctx.stock.bars(self.und, "5m")
        if b is None or len(b) < 30 or not self.new_bar("e", b):
            return
        ivr = self.ivr(); r = ind.rsi(b.close).iloc[-1]
        self.state["ivr"] = None if ivr is None else round(float(ivr), 1)
        if ivr is None or ivr < 30 or r > 30:
            return
        ex = self.expiry(0)
        ks = self.pick_strike(self.und, ex, "P", 0.25) if ex else None
        if ks is None:
            return
        kl = ks - 2
        qs, ql = self.option_quote(self.und, ex, "P", ks), self.option_quote(self.und, ex, "P", kl)
        if not qs or not ql:
            return
        credit = qs["bid"] - ql["ask"]
        if credit < 0.15:
            return
        max_loss = (2 - credit) * 100 + 1.3
        n = int(self.equity() * 0.4 // max_loss)
        if n < 1:
            return
        self.state["credit"] = credit
        if self.trade_option(self.und, ex, "P", kl, n, f"long wing {kl} IVR={ivr:.0f} RSI={r:.0f}") is not None:
            self.trade_option(self.und, ex, "P", ks, -n, f"short put {ks} credit~{credit:.2f}")
            self.count_trade()

    def manage(self):
        ps = self.option_positions()
        if len(ps) == 1:  # orphan long wing - close it
            self.flat_all("incomplete spread"); return
        cur = sum(self.mark(p) * (-1 if p.qty < 0 else 1) for p in ps)  # = -(spread value) per unit
        spread_val = -cur
        credit = self.state.get("credit", 0.3)
        if spread_val <= credit * 0.5:
            self.flat_all(f"50% of credit captured ({spread_val:.2f})")
        elif spread_val >= credit * 3:
            self.flat_all(f"loss stop: spread {spread_val:.2f} vs credit {credit:.2f}")


# ------------------------------------------------------------------------------------------ O05
class NVDAOptionsBreakout(OptionAgent):
    name = "O05_NVDA_ORB30_Opts"
    strategy = "NVDA 30-min opening-range breakout with volume confirmation (1.5x OR avg) -> buy ~0.45-delta weekly call/put; +60%/-35%"
    instruments = ["NVDA weekly options"]
    und = "NVDA"
    target, stop = 0.6, -0.35

    def entry(self):
        if self.mso() > 240:
            return
        t = self.today_bars(self.und)
        if t is None or len(t) < 31:
            return
        o = t.iloc[:30]
        hi, lo, av = o.high.max(), o.low.min(), o.volume.mean()
        last = t.iloc[-1]
        if last.volume < 1.5 * av:
            return
        if last.close > hi:
            self.buy("C", 0.45, 0, f"OR30 break up vol x{last.volume/av:.1f}")
        elif last.close < lo:
            self.buy("P", 0.45, 0, f"OR30 break down vol x{last.volume/av:.1f}")


# ------------------------------------------------------------------------------------------ O06
class QQQRSIReversalOptions(OptionAgent):
    name = "O06_QQQ_RSI_Reversal_Opts"
    strategy = "QQQ 5-min RSI(14)<25 & below lower Bollinger -> buy ~0.5-delta 1-3DTE call (mirror for puts); exit RSI crosses 50, +30%/-25%"
    instruments = ["QQQ short-dated options"]
    und = "QQQ"
    target, stop, max_trades, budget_frac = 0.3, -0.25, 3, 0.25

    def entry(self):
        b = self.ctx.stock.bars(self.und, "5m")
        if b is None or len(b) < 30 or not self.new_bar("e", b):
            return
        r = ind.rsi(b.close).iloc[-1]
        m, up, lo = ind.bollinger(b.close)
        c = b.close.iloc[-1]
        if r < 25 and c < lo.iloc[-1]:
            self.buy("C", 0.5, 1, f"oversold RSI={r:.0f}")
        elif r > 75 and c > up.iloc[-1]:
            self.buy("P", 0.5, 1, f"overbought RSI={r:.0f}")

    def extra_exit(self):
        b = self.ctx.stock.bars(self.und, "5m")
        r = ind.rsi(b.close).iloc[-1]
        cp = self.option_positions()[0].meta["cp"]
        if (cp == "C" and r > 50) or (cp == "P" and r < 50):
            self.flat_all(f"RSI back through 50 ({r:.0f})")


OPTION_AGENTS = [SPY0DTEORB, QQQEmaVwapOptions, SPYStraddleSqueeze, IVRPutCreditSpread, NVDAOptionsBreakout,
                 QQQRSIReversalOptions]
