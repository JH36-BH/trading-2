"""Crypto spot agents (24/7, long-only spot, Coinbase prices, taker fee + real bid/ask)."""
import time
import numpy as np, pandas as pd
from .agent_base import Agent
from . import indicators as ind
from .config import now_et, CRYPTO_COINS


class CryptoAgent(Agent):
    asset_class = "crypto"

    def bars(self, coin, tf):
        return self.ctx.crypto.bars(coin, tf)

    def new_bar(self, key, df):
        if df is None or df.empty:
            return False
        ts = str(df.index[-1])
        if self.state.get("bar_" + key) == ts:
            return False
        self.state["bar_" + key] = ts
        return True

    def mid(self, coin):
        t = self.ctx.crypto.ticker(coin)
        return (t["bid"] + t["ask"]) / 2 if t else None

    def step(self):
        self.logic()


# ------------------------------------------------------------------------------------------ C01
class BTCEmaCross(CryptoAgent):
    name = "C01_BTC_EMA_Cross"
    strategy = "BTC 15-min EMA(12)/EMA(26) crossover: long when fast>slow, cash otherwise"
    instruments = ["BTC-USD"]

    def logic(self):
        b = self.bars("BTC", "15m")
        if b is None or len(b) < 40 or not self.new_bar("b", b):
            return
        up = ind.ema(b.close, 12).iloc[-1] > ind.ema(b.close, 26).iloc[-1]
        if up and self.qty("BTC-USD") == 0:
            self.target_crypto("BTC", self.acct.cash * 0.98, "EMA12>EMA26")
        elif not up and self.qty("BTC-USD") > 0:
            self.target_crypto("BTC", 0, "EMA12<EMA26")


# ------------------------------------------------------------------------------------------ C02
class ETHRsi(CryptoAgent):
    name = "C02_ETH_RSI_Reversion"
    strategy = "ETH 5-min RSI(14)<25 buy, exit RSI>55, -3% stop or 24h time stop"
    instruments = ["ETH-USD"]

    def logic(self):
        b = self.bars("ETH", "5m")
        if b is None or len(b) < 30 or not self.new_bar("e", b):
            return
        r = ind.rsi(b.close).iloc[-1]
        p = self.acct.positions.get("ETH-USD")
        if p:
            c = b.close.iloc[-1]
            age_h = (time.time() - self.state.get("t_in", time.time())) / 3600
            if r > 55 or c < p.avg * 0.97 or age_h > 24:
                self.target_crypto("ETH", 0, f"exit RSI={r:.0f} age={age_h:.1f}h")
        elif r < 25:
            if self.target_crypto("ETH", self.acct.cash * 0.98, f"RSI={r:.0f}<25"):
                self.state["t_in"] = time.time()


# ------------------------------------------------------------------------------------------ C03
class SOLBollinger(CryptoAgent):
    name = "C03_SOL_Bollinger"
    strategy = "SOL 15-min Bollinger(20,2): buy close below lower band, exit at middle band, -4% stop"
    instruments = ["SOL-USD"]

    def logic(self):
        b = self.bars("SOL", "15m")
        if b is None or len(b) < 30 or not self.new_bar("s", b):
            return
        m, up, lo = ind.bollinger(b.close)
        c = b.close.iloc[-1]
        p = self.acct.positions.get("SOL-USD")
        if p:
            if c >= m.iloc[-1] or c < p.avg * 0.96:
                self.target_crypto("SOL", 0, "mid-band exit" if c >= m.iloc[-1] else "stop -4%")
        elif c < lo.iloc[-1]:
            self.target_crypto("SOL", self.acct.cash * 0.98, "close<lower BB")


# ------------------------------------------------------------------------------------------ C04
class BTCGrid(CryptoAgent):
    name = "C04_BTC_Grid"
    strategy = "BTC grid: 10 buy levels every 1% below anchor ($280 each), sell each lot +1% above its level; re-anchor if +4% with no lots"
    instruments = ["BTC-USD"]
    STEP, N, LOT = 0.01, 10, 280.0

    def logic(self):
        m = self.mid("BTC")
        if not m:
            return
        st = self.state
        lots = st.setdefault("lots", {})  # level index -> qty
        if "anchor" not in st or (not lots and m > st["anchor"] * 1.04):
            st["anchor"] = m
            self.note(f"grid anchored at {m:.2f}")
        a = st["anchor"]
        for i in range(1, self.N + 1):
            lvl = a * (1 - self.STEP * i)
            k = str(i)
            if k in lots:
                if m >= lvl * (1 + self.STEP):
                    q = min(lots[k], self.qty("BTC-USD"))
                    if self.trade_crypto("BTC", -q, f"grid sell L{i} {lvl*(1+self.STEP):.0f}"):
                        lots.pop(k)
            elif m <= lvl and self.acct.cash > self.LOT * 0.5:
                before = self.qty("BTC-USD")
                if self.trade_crypto("BTC", min(self.LOT, self.acct.cash * 0.99) / m, f"grid buy L{i} {lvl:.0f}"):
                    lots[k] = self.qty("BTC-USD") - before


# ------------------------------------------------------------------------------------------ C05
class CryptoDonchian(CryptoAgent):
    name = "C05_Crypto_Donchian"
    strategy = "Hourly Donchian/turtle on BTC, ETH, SOL: buy close > prior 20-bar high, exit close < prior 10-bar low"
    instruments = ["BTC-USD", "ETH-USD", "SOL-USD"]

    def logic(self):
        for coin in ["BTC", "ETH", "SOL"]:
            b = self.bars(coin, "1h")
            if b is None or len(b) < 25 or not self.new_bar(coin, b):
                continue
            c = b.close.iloc[-1]
            hi, lo = b.high.iloc[-21:-1].max(), b.low.iloc[-11:-1].min()
            if self.qty(f"{coin}-USD") > 0 and c < lo:
                self.target_crypto(coin, 0, f"10-bar low exit {c:.2f}<{lo:.2f}")
            elif self.qty(f"{coin}-USD") == 0 and c > hi:
                self.target_crypto(coin, min(1000, self.acct.cash * 0.98), f"20-bar breakout {c:.2f}>{hi:.2f}")


# ------------------------------------------------------------------------------------------ C06
class FundingContrarian(CryptoAgent):
    name = "C06_Funding_Contrarian"
    strategy = "Perp funding-rate positioning (OKX): long spot coins whose funding < -0.01%/8h or z<-1.5 vs 10-day history (crowded shorts); exit z>0.5"
    instruments = ["BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD", "DOGE-USD"]

    def logic(self):
        if time.time() - self.state.get("last", 0) < 900:
            return
        self.state["last"] = time.time()
        zs = {}
        for sym in self.instruments:
            coin = sym.split("-")[0]
            f = self.ctx.crypto.funding_history(coin)
            if not f or len(f["hist"]) < 10:
                continue
            h = np.array(f["hist"])
            z = (f["current"] - h.mean()) / (h.std() + 1e-9)
            zs[coin] = round(float(z), 2)
            held = self.qty(sym) > 0
            if held and z > 0.5 and f["current"] > 0:
                self.target_crypto(coin, 0, f"funding normalized z={z:.2f}")
            elif not held and (f["current"] < -0.0001 or z < -1.5):
                self.target_crypto(coin, min(600, self.acct.cash * 0.98), f"funding {f['current']*100:.4f}% z={z:.2f}")
        self.state["z"] = zs


# ------------------------------------------------------------------------------------------ C07
class CryptoXSMomentum(CryptoAgent):
    name = "C07_Crypto_XS_Momentum"
    strategy = "Cross-sectional momentum over 10 coins: every 4h rank 72h return / 72h vol, hold top 3 with positive score"
    instruments = [f"{c}-USD" for c in CRYPTO_COINS]

    def logic(self):
        if time.time() - self.state.get("last", 0) < 4 * 3600:
            return
        sc = []
        for coin in CRYPTO_COINS:
            b = self.bars(coin, "1h")
            if b is None or len(b) < 80:
                continue
            c = b.close.iloc[-73:]
            r = c.pct_change().dropna()
            sc.append(((c.iloc[-1] / c.iloc[0] - 1) / (r.std() * np.sqrt(72) + 1e-9), coin))
        if len(sc) < 5:
            return
        self.state["last"] = time.time()
        sc.sort(reverse=True)
        top = [c for s, c in sc[:3] if s > 0]
        for sym in list(self.acct.positions):
            if sym.split("-")[0] not in top:
                self.target_crypto(sym.split("-")[0], 0, "left top-3")
        eq = self.equity()
        for c in top:
            self.target_crypto(c, eq / 3 * 0.97, f"top-3 momentum", tol=0.2)
        self.state["rank"] = [(c, round(float(s), 2)) for s, c in sc]


# ------------------------------------------------------------------------------------------ C08
class ETHBTCRelValue(CryptoAgent):
    name = "C08_ETH_BTC_RelValue"
    strategy = "ETH/BTC log-ratio z-score (15-min, 1-day window): z<-2 hold ETH, z>2 hold BTC, exit |z|<0.3"
    instruments = ["ETH-USD", "BTC-USD"]

    def logic(self):
        e, b = self.bars("ETH", "15m"), self.bars("BTC", "15m")
        if e is None or b is None or not self.new_bar("x", e):
            return
        j = pd.concat([e.close, b.close], axis=1, keys=["e", "b"]).dropna().iloc[-97:]
        if len(j) < 60:
            return
        lr = np.log(j.e / j.b)
        z = (lr.iloc[-1] - lr.iloc[:-1].mean()) / lr.iloc[:-1].std()
        self.state["z"] = round(float(z), 2)
        held = next(iter(self.acct.positions), None)
        if held and abs(z) < 0.3:
            self.target_crypto(held.split("-")[0], 0, f"ratio reverted z={z:.2f}")
        elif not held and z < -2:
            self.target_crypto("ETH", self.acct.cash * 0.98, f"ETH cheap vs BTC z={z:.2f}")
        elif not held and z > 2:
            self.target_crypto("BTC", self.acct.cash * 0.98, f"BTC cheap vs ETH z={z:.2f}")


# ------------------------------------------------------------------------------------------ C09
class BTCOrderBook(CryptoAgent):
    name = "C09_BTC_OrderBook_Imbalance"
    strategy = "BTC L2 order-book imbalance (+-0.2% of mid) >0.35 with 1-min close>EMA20 -> long; exit imbalance<-0.2, +0.8%/-0.5%, 60-min timeout"
    instruments = ["BTC-USD"]

    def logic(self):
        b = self.bars("BTC", "1m")
        if b is None or len(b) < 30 or not self.new_bar("b", b):
            return
        imb = self.ctx.crypto.book_imbalance("BTC")
        if imb is None:
            return
        self.state["imb"] = round(imb, 3)
        m = self.mid("BTC")
        p = self.acct.positions.get("BTC-USD")
        if p:
            age = (time.time() - self.state.get("t_in", time.time())) / 60
            r = m / p.avg - 1
            if imb < -0.2 or r > 0.008 or r < -0.005 or age > 60:
                self.target_crypto("BTC", 0, f"exit imb={imb:.2f} r={r:+.2%} age={age:.0f}m")
        elif imb > 0.35 and b.close.iloc[-1] > ind.ema(b.close, 20).iloc[-1]:
            if self.target_crypto("BTC", self.acct.cash * 0.98, f"bid imbalance {imb:.2f}"):
                self.state["t_in"] = time.time()


# ------------------------------------------------------------------------------------------ C10
class CryptoMACD(CryptoAgent):
    name = "C10_Crypto_MACD_1h"
    strategy = "Hourly MACD(12,26,9) histogram cross on ETH, SOL, AVAX, LINK: long when hist turns >0, exit when <0"
    instruments = ["ETH-USD", "SOL-USD", "AVAX-USD", "LINK-USD"]

    def logic(self):
        for sym in self.instruments:
            coin = sym.split("-")[0]
            b = self.bars(coin, "1h")
            if b is None or len(b) < 40 or not self.new_bar(coin, b):
                continue
            _, _, h = ind.macd(b.close)
            if self.qty(sym) > 0 and h.iloc[-1] < 0:
                self.target_crypto(coin, 0, "MACD hist<0")
            elif self.qty(sym) == 0 and h.iloc[-1] > 0 and h.iloc[-2] <= 0:
                self.target_crypto(coin, min(740, self.acct.cash * 0.98), "MACD hist cross >0")


# ------------------------------------------------------------------------------------------ C11
class CryptoKalman(CryptoAgent):
    name = "C11_Crypto_Kalman_Trend"
    strategy = "Kalman local-linear-trend on 15-min BTC and ETH; long when filtered slope z>0.5, cash when z<0"
    instruments = ["BTC-USD", "ETH-USD"]

    def logic(self):
        for coin in ["BTC", "ETH"]:
            b = self.bars(coin, "15m")
            if b is None or len(b) < 150 or not self.new_bar(coin, b):
                continue
            _, sl = ind.kalman_trend(b.close.values)
            z = sl[-1] / (np.std(sl[-200:]) + 1e-12)
            self.state[f"z_{coin}"] = round(float(z), 2)
            sym = f"{coin}-USD"
            if self.qty(sym) > 0 and z < 0:
                self.target_crypto(coin, 0, f"slope z={z:.2f}<0")
            elif self.qty(sym) == 0 and z > 0.5:
                self.target_crypto(coin, min(1480, self.acct.cash * 0.98), f"slope z={z:.2f}>0.5")


CRYPTO_AGENTS = [BTCEmaCross, ETHRsi, SOLBollinger, BTCGrid, CryptoDonchian, FundingContrarian, CryptoXSMomentum,
                 ETHBTCRelValue, BTCOrderBook, CryptoMACD, CryptoKalman]
