"""US stock / ETF strategy agents. Cash account: long-only, no margin, fractional shares.
Bearish exposure, where used, is via inverse ETFs (SH, PSQ) - buyable in a cash account."""
import numpy as np, pandas as pd
from .agent_base import Agent, StockAgentMixin
from . import indicators as ind
from .config import now_et


class StockAgent(StockAgentMixin, Agent):
    asset_class = "stock"
    intraday_only = False

    def step(self):
        if self.intraday_only and self.mtc() < 5:
            if self.acct.positions:
                self.flat_all("EOD flat (intraday strategy)")
            return
        self.logic()


# ------------------------------------------------------------------------------------------ S01
class EMACrossQQQ(StockAgent):
    name = "S01_EMA_Cross_QQQ"
    strategy = "5-min EMA(9)/EMA(21) trend: long QQQ when fast>slow, rotate to inverse PSQ when fast<slow"
    instruments = ["QQQ", "PSQ"]

    def logic(self):
        b = self.ctx.stock.bars("QQQ", "5m")
        if b is None or len(b) < 30 or not self.new_bar("q", b):
            return
        f, s = ind.ema(b.close, 9).iloc[-1], ind.ema(b.close, 21).iloc[-1]
        regime = "long" if f > s else "short"
        if self.state.get("regime") == regime and self.acct.positions:
            return
        eq = self.equity()
        if regime == "long":
            self.flat_stock("PSQ", "EMA cross up"); self.target_stock("QQQ", eq * 0.97, "EMA9>EMA21")
        else:
            self.flat_stock("QQQ", "EMA cross down"); self.target_stock("PSQ", eq * 0.97, "EMA9<EMA21")
        self.state["regime"] = regime


# ------------------------------------------------------------------------------------------ S02
class MACDSPY(StockAgent):
    name = "S02_MACD_SPY"
    strategy = "15-min MACD(12,26,9) histogram sign: long SPY when >0, inverse SH when <0"
    instruments = ["SPY", "SH"]

    def logic(self):
        b = self.ctx.stock.bars("SPY", "15m")
        if b is None or len(b) < 40 or not self.new_bar("s", b):
            return
        _, _, h = ind.macd(b.close)
        regime = "long" if h.iloc[-1] > 0 else "short"
        if self.state.get("regime") == regime and self.acct.positions:
            return
        eq = self.equity()
        if regime == "long":
            self.flat_stock("SH", "MACD hist>0"); self.target_stock("SPY", eq * 0.97, "MACD hist>0")
        else:
            self.flat_stock("SPY", "MACD hist<0"); self.target_stock("SH", eq * 0.97, "MACD hist<0")
        self.state["regime"] = regime


# ------------------------------------------------------------------------------------------ S03
class RSI2Connors(StockAgent):
    name = "S03_RSI2_Connors"
    strategy = "Daily Connors RSI(2)<10 dip-buy above 200-day SMA, exit when close>5-day SMA (evaluated 15:45-15:55)"
    instruments = ["SPY", "QQQ", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "NVDA", "JPM", "XOM", "IWM", "DIA"]

    def logic(self):
        if not (5 <= self.mtc() <= 15) or not self.once_per_day("eval"):
            return
        for sym in list(self.acct.positions):
            c = self.daily_closes_live(sym)
            if c is not None and c.iloc[-1] > ind.sma(c, 5).iloc[-1]:
                self.flat_stock(sym, "close>SMA5 exit")
        slots = 3 - len(self.acct.positions)
        cands = []
        for sym in self.instruments:
            if sym in self.acct.positions:
                continue
            c = self.daily_closes_live(sym)
            if c is None or len(c) < 201:
                continue
            r2 = ind.rsi(c, 2).iloc[-1]
            if c.iloc[-1] > ind.sma(c, 200).iloc[-1] and r2 < 10:
                cands.append((r2, sym))
        for r2, sym in sorted(cands)[:max(0, slots)]:
            self.target_stock(sym, min(self.equity() / 3, self.acct.cash), f"RSI2={r2:.1f}<10 & >SMA200")


# ------------------------------------------------------------------------------------------ S04
class BollingerIntraday(StockAgent):
    name = "S04_Bollinger_Reversion"
    strategy = "5-min Bollinger(20,2) lower-band touch + RSI<35 buy, exit at middle band or -1.5% stop; flat by close"
    instruments = ["AAPL", "MSFT", "GOOGL"]
    intraday_only = True

    def logic(self):
        for sym in self.instruments:
            b = self.ctx.stock.bars(sym, "5m")
            if b is None or len(b) < 30 or not self.new_bar(sym, b):
                continue
            m, up, lo = ind.bollinger(b.close)
            r = ind.rsi(b.close).iloc[-1]
            c = b.close.iloc[-1]
            if self.qty(sym) > 0:
                ent = self.acct.positions[sym].avg
                if c >= m.iloc[-1] or c < ent * 0.985:
                    self.flat_stock(sym, "mid-band exit" if c >= m.iloc[-1] else "stop -1.5%")
            elif c < lo.iloc[-1] and r < 35 and self.mtc() > 30:
                self.target_stock(sym, min(1000, self.acct.cash), f"close<lowerBB, RSI={r:.0f}")


# ------------------------------------------------------------------------------------------ S05
class DonchianTurtle(StockAgent):
    name = "S05_Donchian_Turtle"
    strategy = "Turtle: buy 20-day high breakout, exit 10-day low or 2xATR stop; ATR risk-parity sizing (1% risk/ATR)"
    instruments = ["NVDA", "AMD", "TSLA", "META", "AMZN", "GOOGL", "QQQ", "GLD", "TLT", "IWM", "AVGO", "NFLX"]

    def logic(self):
        st = self.state.setdefault("stops", {})
        for sym in self.instruments:
            d = self.ctx.stock.daily.get(sym)
            p = self.ctx.stock.price(sym)
            if d is None or len(d) < 25 or not p:
                continue
            hi20, lo10 = d.high.iloc[-20:].max(), d.low.iloc[-10:].min()
            a = ind.atr(d, 20).iloc[-1]
            if self.qty(sym) > 0:
                if p < lo10 or p < st.get(sym, 0):
                    self.flat_stock(sym, "10-day low exit" if p < lo10 else "2N stop"); st.pop(sym, None)
            elif p > hi20 and len(self.acct.positions) < 4:
                eq = self.equity()
                shares = (eq * 0.01) / a
                dollars = min(shares * p, 1000, self.acct.cash)
                if self.target_stock(sym, dollars, f"20d breakout {p:.2f}>{hi20:.2f}"):
                    st[sym] = p - 2 * a


# ------------------------------------------------------------------------------------------ S06
class ORBStocks(StockAgent):
    name = "S06_ORB15_Stocks"
    strategy = "15-min opening-range breakout long on high-beta names, stop at range midpoint, 2R target, flat by close"
    instruments = ["TSLA", "NVDA", "AMD"]
    intraday_only = True

    def logic(self):
        if self.mtc() < 15:
            return
        for sym in self.instruments:
            t = self.today_bars(sym)
            if t is None or len(t) < 16:
                continue
            orb = t.iloc[:15]
            hi, lo = orb.high.max(), orb.low.min()
            mid = (hi + lo) / 2
            c = t.close.iloc[-1]
            key = f"traded_{sym}"
            if self.qty(sym) > 0:
                if c < mid or c > hi + 2 * (hi - mid):
                    self.flat_stock(sym, "ORB stop (mid)" if c < mid else "ORB 2R target")
            elif self.state.get(key) != self.today_key() and c > hi and self.mtc() > 60:
                if self.target_stock(sym, min(1000, self.acct.cash), f"break OR high {hi:.2f}"):
                    self.state[key] = self.today_key()


# ------------------------------------------------------------------------------------------ S07
class VWAPReversion(StockAgent):
    name = "S07_VWAP_Reversion"
    strategy = "Intraday buy when price < VWAP - 2 sigma of VWAP deviation (after 10:00), exit at VWAP or -3.5 sigma stop"
    instruments = ["TSLA", "PLTR", "COIN"]
    intraday_only = True

    def logic(self):
        for sym in self.instruments:
            t = self.today_bars(sym)
            if t is None or len(t) < 30:
                continue
            vw = ind.vwap_intraday(t)
            dev = t.close - vw
            sd = dev.std()
            if not sd or np.isnan(sd):
                continue
            z = dev.iloc[-1] / sd
            if self.qty(sym) > 0:
                if z >= 0 or z < -3.5:
                    self.flat_stock(sym, f"VWAP exit z={z:.2f}")
            elif z < -2 and self.mtc() > 30:
                self.target_stock(sym, min(1000, self.acct.cash), f"VWAP dev z={z:.2f}")


# ------------------------------------------------------------------------------------------ S08
class ATRVolBreakout(StockAgent):
    name = "S08_ATR_Vol_Breakout"
    strategy = "Larry Williams volatility breakout: buy when price > open + 0.6 x prior-day range, stop at open, exit at close"
    instruments = ["QQQ", "SPY", "IWM"]
    intraday_only = True

    def logic(self):
        for sym in self.instruments:
            t = self.today_bars(sym)
            d = self.ctx.stock.daily.get(sym)
            if t is None or len(t) < 5 or d is None or d.empty:
                continue
            o = t.open.iloc[0]
            rng = d.high.iloc[-1] - d.low.iloc[-1]
            trig = o + 0.6 * rng
            p = self.ctx.stock.price(sym)
            key = f"traded_{sym}"
            if self.qty(sym) > 0:
                if p < o:
                    self.flat_stock(sym, "fell back below open")
            elif self.state.get(key) != self.today_key() and p and p > trig and self.mtc() > 30:
                if self.target_stock(sym, min(1000, self.acct.cash), f"vol breakout {p:.2f}>{trig:.2f}"):
                    self.state[key] = self.today_key()


# ------------------------------------------------------------------------------------------ S09
class KeltnerTrend(StockAgent):
    name = "S09_Keltner_Trend"
    strategy = "15-min Keltner channel (EMA20 +/- 2xATR) upper-band breakout long, exit on close below EMA20"
    instruments = ["META", "AMZN", "MSFT"]

    def logic(self):
        for sym in self.instruments:
            b = self.ctx.stock.bars(sym, "15m")
            if b is None or len(b) < 40 or not self.new_bar(sym, b):
                continue
            m, up, lo = ind.keltner(b, 20, 2.0)
            c = b.close.iloc[-1]
            if self.qty(sym) > 0 and c < m.iloc[-1]:
                self.flat_stock(sym, "close<EMA20")
            elif self.qty(sym) == 0 and c > up.iloc[-1]:
                self.target_stock(sym, min(1000, self.acct.cash), "close>upper Keltner")


# ------------------------------------------------------------------------------------------ S10
LARGE = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "JPM", "V", "UNH", "XOM", "LLY", "MA",
         "HD", "COST", "NFLX", "AMD", "CRM", "ORCL", "BAC", "WMT", "PG", "KO", "PEP"]


class GapFade(StockAgent):
    name = "S10_Gap_Fade"
    strategy = "Fade opening gap-downs >1% in mega-caps: buy at 9:35, target prior close (gap fill), -1.5% stop, flat by close"
    instruments = LARGE
    intraday_only = True

    def logic(self):
        for sym, p in list(self.acct.positions.items()):
            px = self.ctx.stock.price(sym)
            tgt = self.state.get("tgt", {}).get(sym)
            if px and (px >= (tgt or 1e9) or px < p.avg * 0.985):
                self.flat_stock(sym, "gap filled" if px >= (tgt or 1e9) else "stop -1.5%")
        if not (5 <= self.mso() <= 10) or not self.once_per_day("scan"):
            return
        gaps = []
        for sym in self.instruments:
            t = self.today_bars(sym); d = self.ctx.stock.daily.get(sym)
            if t is None or t.empty or d is None or d.empty:
                continue
            g = t.open.iloc[0] / d.close.iloc[-1] - 1
            if g < -0.01:
                gaps.append((g, sym, d.close.iloc[-1]))
        self.state["tgt"] = {}
        for g, sym, pc in sorted(gaps)[:3]:
            if self.target_stock(sym, min(1000, self.acct.cash), f"gap {g:.2%}"):
                self.state["tgt"][sym] = pc


# ------------------------------------------------------------------------------------------ S11
class XSMomentum(StockAgent):
    name = "S11_XS_Momentum"
    strategy = "Cross-sectional momentum: rank 25 mega-caps by vol-adjusted 20-day return, hold top 3 (buffer: keep while top 5)"
    instruments = LARGE

    def logic(self):
        first = not self.acct.positions and 15 <= self.mso() <= 60
        if not (first or (5 <= self.mtc() <= 12)) or not self.once_per_day("rebal" if not first else "init"):
            return
        sc = []
        for sym in self.instruments:
            c = self.daily_closes_live(sym)
            if c is None or len(c) < 25:
                continue
            r = c.pct_change().iloc[-20:]
            sc.append(((c.iloc[-1] / c.iloc[-21] - 1) / (r.std() * np.sqrt(20) + 1e-9), sym))
        sc.sort(reverse=True)
        top5 = [s for _, s in sc[:5]]
        keep = [s for s in self.acct.positions if s in top5]
        for s in list(self.acct.positions):
            if s not in top5:
                self.flat_stock(s, "dropped out of top 5")
        for _, s in sc:
            if len(keep) >= 3:
                break
            if s not in keep:
                keep.append(s)
        eq = self.equity()
        for s in keep:
            self.target_stock(s, eq / 3 * 0.98, "top-3 momentum", tol=0.15)


# ------------------------------------------------------------------------------------------ S12
class PairsKOPEP(StockAgent):
    name = "S12_Pairs_KO_PEP"
    strategy = "Cointegration pair KO/PEP: OLS hedge on 120d log prices, z of residual; z<-2 hold KO, z>2 hold PEP, exit |z|<0.5 (long-only cheap leg)"
    instruments = ["KO", "PEP"]

    def logic(self):
        a, b = self.daily_closes_live("KO"), self.daily_closes_live("PEP")
        if a is None or b is None or len(a) < 121:
            return
        a, b = a.iloc[-121:], b.iloc[-121:]
        beta, alpha = ind.hedge_ratio(a.iloc[:-1], b.iloc[:-1])
        res = np.log(a) - beta * np.log(b) - alpha
        z = (res.iloc[-1] - res.iloc[:-1].mean()) / res.iloc[:-1].std()
        self.state["z"] = round(float(z), 3)
        held = next(iter(self.acct.positions), None)
        if held and abs(z) < 0.5:
            self.flat_stock(held, f"spread converged z={z:.2f}")
        elif not held and z < -2:
            self.target_stock("KO", self.acct.cash * 0.98, f"KO cheap z={z:.2f}")
        elif not held and z > 2:
            self.target_stock("PEP", self.acct.cash * 0.98, f"PEP cheap z={z:.2f}")


# ------------------------------------------------------------------------------------------ S13
class StatArbPairs(StockAgent):
    name = "S13_ZScore_StatArb"
    strategy = "Intraday z-score stat-arb on 4 sector pairs (15-min log-ratio, 5-day window): |z|>2 buy cheap leg, exit |z|<0.3"
    PAIRS = [("XOM", "CVX"), ("V", "MA"), ("HD", "LOW"), ("JPM", "BAC")]
    instruments = [s for p in PAIRS for s in p]

    def logic(self):
        for x, y in self.PAIRS:
            bx, by = self.ctx.stock.bars(x, "15m"), self.ctx.stock.bars(y, "15m")
            if bx is None or by is None:
                continue
            j = pd.concat([bx.close, by.close], axis=1, keys=["x", "y"]).dropna().iloc[-130:]
            if len(j) < 60:
                continue
            px, py = self.ctx.stock.price(x), self.ctx.stock.price(y)
            if not px or not py:
                continue
            lr = np.log(j.x / j.y)
            z = (np.log(px / py) - lr.mean()) / lr.std()
            key = f"{x}/{y}"
            held = self.state.setdefault("held", {}).get(key)
            if held and abs(z) < 0.3:
                self.flat_stock(held, f"{key} z={z:.2f} converged"); self.state["held"].pop(key)
            elif not held and abs(z) > 2 and self.mtc() > 30:
                leg = x if z < 0 else y
                if self.target_stock(leg, min(750, self.acct.cash), f"{key} z={z:.2f}, {leg} cheap"):
                    self.state["held"][key] = leg


# ------------------------------------------------------------------------------------------ S14
class OUReversion(StockAgent):
    name = "S14_OU_Reversion"
    strategy = "Ornstein-Uhlenbeck fit (AR1) on 15-min log prices of defensive ETFs; buy < mu-1.5 sigma_eq if half-life<40 bars, exit at mu"
    instruments = ["XLU", "XLP", "GLD", "TLT", "XLV"]

    def logic(self):
        for sym in self.instruments:
            b = self.ctx.stock.bars(sym, "15m")
            p = self.ctx.stock.price(sym)
            if b is None or len(b) < 80 or not p:
                continue
            fit = ind.ou_fit(np.log(b.close.iloc[-120:].values))
            if not fit:
                if self.qty(sym) > 0:
                    pass
                continue
            mu, th, sig, hl = fit
            lp = np.log(p)
            if self.qty(sym) > 0:
                if lp >= mu or lp < mu - 3 * sig:
                    self.flat_stock(sym, "reverted to mu" if lp >= mu else "OU stop -3 sigma")
            elif hl < 40 and lp < mu - 1.5 * sig:
                self.target_stock(sym, min(600, self.acct.cash), f"OU z={(lp-mu)/sig:.2f} hl={hl:.1f}")


# ------------------------------------------------------------------------------------------ S15
class KalmanTrendSPY(StockAgent):
    name = "S15_Kalman_Trend_SPY"
    strategy = "Local-linear-trend Kalman filter on 5-min SPY; slope z>+0.5 long SPY, z<-0.5 long SH, else cash"
    instruments = ["SPY", "SH"]

    def logic(self):
        b = self.ctx.stock.bars("SPY", "5m")
        if b is None or len(b) < 100 or not self.new_bar("s", b):
            return
        _, sl = ind.kalman_trend(b.close.iloc[-390:].values)
        z = sl[-1] / (np.std(sl[-200:]) + 1e-12)
        regime = "long" if z > 0.5 else "short" if z < -0.5 else "flat"
        self.state["z"] = round(float(z), 3)
        if self.state.get("regime") == regime:
            return
        eq = self.equity()
        if regime == "long":
            self.flat_stock("SH", "slope up"); self.target_stock("SPY", eq * 0.97, f"Kalman slope z={z:.2f}")
        elif regime == "short":
            self.flat_stock("SPY", "slope down"); self.target_stock("SH", eq * 0.97, f"Kalman slope z={z:.2f}")
        else:
            self.flat_all(f"Kalman slope neutral z={z:.2f}")
        self.state["regime"] = regime


# ------------------------------------------------------------------------------------------ S16
class HurstRegime(StockAgent):
    name = "S16_Hurst_Regime_QQQ"
    strategy = "Rolling Hurst exponent on 5-min QQQ: H>0.55 trend-follow (EMA20/50, PSQ when down), H<0.45 mean-revert (z<-1.5 buy), else cash"
    instruments = ["QQQ", "PSQ"]

    def logic(self):
        b = self.ctx.stock.bars("QQQ", "5m")
        if b is None or len(b) < 120 or not self.new_bar("q", b):
            return
        c = b.close
        H = ind.hurst(np.log(c.iloc[-300:].values), 30)
        self.state["H"] = round(float(H), 3) if H == H else None
        eq = self.equity()
        if H != H:
            return
        if H > 0.55:
            want = "QQQ" if ind.ema(c, 20).iloc[-1] > ind.ema(c, 50).iloc[-1] else "PSQ"
            other = "PSQ" if want == "QQQ" else "QQQ"
            self.flat_stock(other, f"trend regime H={H:.2f}")
            if self.qty(want) == 0:
                self.target_stock(want, eq * 0.97, f"trend regime H={H:.2f}")
        elif H < 0.45:
            z = ind.zscore(c, 20).iloc[-1]
            self.flat_stock("PSQ", "MR regime")
            if self.qty("QQQ") > 0 and z > 0:
                self.flat_stock("QQQ", f"MR exit z={z:.2f}")
            elif self.qty("QQQ") == 0 and z < -1.5:
                self.target_stock("QQQ", eq * 0.97, f"MR entry z={z:.2f} H={H:.2f}")
        else:
            if self.acct.positions:
                self.flat_all(f"random-walk regime H={H:.2f}")


# ------------------------------------------------------------------------------------------ S17
class SectorRotation(StockAgent):
    name = "S17_Sector_Rotation"
    strategy = "Relative-strength sector rotation: hold top-3 SPDR sector ETFs by 10-day return, keep while in top 4 (daily 15:50)"
    instruments = ["XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLB", "XLU", "XLRE", "XLC"]

    def logic(self):
        first = not self.acct.positions and 15 <= self.mso() <= 60
        if not (first or (5 <= self.mtc() <= 12)) or not self.once_per_day("init" if first else "rebal"):
            return
        sc = []
        for sym in self.instruments:
            c = self.daily_closes_live(sym)
            if c is not None and len(c) > 11:
                sc.append((c.iloc[-1] / c.iloc[-11] - 1, sym))
        sc.sort(reverse=True)
        top4 = [s for _, s in sc[:4]]
        for s in list(self.acct.positions):
            if s not in top4:
                self.flat_stock(s, "fell out of top 4")
        keep = [s for s in self.acct.positions]
        for _, s in sc:
            if len(keep) >= 3:
                break
            if s not in keep:
                keep.append(s)
        eq = self.equity()
        for s in keep:
            self.target_stock(s, eq / 3 * 0.98, "top-3 10d RS", tol=0.15)


# ------------------------------------------------------------------------------------------ S18
class OvernightEdge(StockAgent):
    name = "S18_Overnight_Drift"
    strategy = "Statistical overnight-return anomaly: buy SPY+QQQ at 15:55, sell at 9:35 next session"
    instruments = ["SPY", "QQQ"]

    def logic(self):
        since = self.mso()
        if 5 <= since <= 20 and self.acct.positions and self.once_per_day("sell"):
            self.flat_all("morning exit")
        if 2 <= self.mtc() <= 6 and not self.acct.positions and self.once_per_day("buy"):
            eq = self.equity()
            self.target_stock("SPY", eq * 0.49, "overnight hold")
            self.target_stock("QQQ", eq * 0.49, "overnight hold")


STOCK_AGENTS = [EMACrossQQQ, MACDSPY, RSI2Connors, BollingerIntraday, DonchianTurtle, ORBStocks, VWAPReversion,
                ATRVolBreakout, KeltnerTrend, GapFade, XSMomentum, PairsKOPEP, StatArbPairs, OUReversion,
                KalmanTrendSPY, HurstRegime, SectorRotation, OvernightEdge]
