"""Live market data from free public sources.

Stocks/ETFs: Yahoo Finance via yfinance (1m intraday bars, daily bars).
Options: Yahoo option chains (IV/bid/ask, typically ~15 min delayed) -> priced off the LIVE underlying via Black-Scholes.
Crypto: Coinbase Exchange public REST (candles, ticker bid/ask, L2 book); OKX public perp funding rates.
"""
import time, math, logging, datetime as dt
import numpy as np, pandas as pd, requests
from scipy.stats import norm
from .config import ET, RISK_FREE, now_et

log = logging.getLogger("data")
UA = {"User-Agent": "paper-trading-desk/1.0"}
CB = "https://api.exchange.coinbase.com"


def _get(url, params=None, timeout=10, tries=3):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=timeout, headers=UA)
            if r.status_code == 429:
                time.sleep(1.5 * (i + 1)); continue
            r.raise_for_status()
            return r.json()
        except Exception as e:  # network blips
            last = e; time.sleep(0.7 * (i + 1))
    raise RuntimeError(f"GET failed {url}: {last}")


# ---------------------------------------------------------------- crypto
class CryptoData:
    GRAN = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "1d": 86400}
    REFRESH = {"1m": 55, "5m": 90, "15m": 120, "1h": 300, "6h": 1800, "1d": 3600}

    def __init__(self, coins):
        self.coins = coins
        self.candles = {}   # (coin, tf) -> (fetched_at, df)
        self.tickers = {}   # coin -> (fetched_at, dict)
        self.funding = {}   # coin -> (fetched_at, float list)
        self.books = {}
        self.errors = 0

    def bars(self, coin, tf="1m"):
        key = (coin, tf)
        c = self.candles.get(key)
        if c is None or time.time() - c[0] > self.REFRESH[tf]:
            try:
                g = self.GRAN[tf]
                raw = _get(f"{CB}/products/{coin}-USD/candles", {"granularity": g})
                df = pd.DataFrame(raw, columns=["t", "low", "high", "open", "close", "volume"])
                df["t"] = pd.to_datetime(df["t"], unit="s", utc=True).dt.tz_convert(ET)
                df = df.set_index("t").sort_index()[["open", "high", "low", "close", "volume"]].astype(float)
                # drop the in-progress candle (no lookahead: signals use completed bars only)
                cutoff = pd.Timestamp(now_et()) - pd.Timedelta(seconds=g)
                df = df[df.index <= cutoff]
                self.candles[key] = (time.time(), df)
                time.sleep(0.12)
            except Exception as e:
                self.errors += 1
                log.warning("candles %s %s: %s", coin, tf, e)
                if c is None:
                    return None
        return self.candles[key][1]

    def ticker(self, coin, max_age=20):
        c = self.tickers.get(coin)
        if c is None or time.time() - c[0] > max_age:
            try:
                t = _get(f"{CB}/products/{coin}-USD/ticker")
                d = {"bid": float(t["bid"]), "ask": float(t["ask"]), "price": float(t["price"]), "time": t.get("time")}
                self.tickers[coin] = (time.time(), d)
                time.sleep(0.1)
            except Exception as e:
                self.errors += 1
                log.warning("ticker %s: %s", coin, e)
                if c is None:
                    return None
        return self.tickers[coin][1]

    def book_imbalance(self, coin, depth_pct=0.002):
        """(bid_vol - ask_vol)/(bid_vol + ask_vol) within +-depth_pct of mid from Coinbase L2 book."""
        try:
            b = _get(f"{CB}/products/{coin}-USD/book", {"level": 2})
            bids = np.array([[float(p), float(s)] for p, s, _ in b["bids"]])
            asks = np.array([[float(p), float(s)] for p, s, _ in b["asks"]])
            mid = (bids[0, 0] + asks[0, 0]) / 2
            bv = bids[bids[:, 0] >= mid * (1 - depth_pct), 1].sum()
            av = asks[asks[:, 0] <= mid * (1 + depth_pct), 1].sum()
            time.sleep(0.1)
            return (bv - av) / (bv + av) if bv + av > 0 else 0.0
        except Exception as e:
            self.errors += 1; log.warning("book %s: %s", coin, e); return None

    def funding_history(self, coin, max_age=900):
        """Recent 8h funding rates for the coin's USDT perpetual on OKX (newest first)."""
        c = self.funding.get(coin)
        if c is None or time.time() - c[0] > max_age:
            try:
                r = _get("https://www.okx.com/api/v5/public/funding-rate-history",
                         {"instId": f"{coin}-USDT-SWAP", "limit": 30})
                hist = [float(x["realizedRate"] or x["fundingRate"]) for x in r["data"]]
                cur = _get("https://www.okx.com/api/v5/public/funding-rate", {"instId": f"{coin}-USDT-SWAP"})
                curr = float(cur["data"][0]["fundingRate"])
                self.funding[coin] = (time.time(), {"current": curr, "hist": hist})
            except Exception as e:
                self.errors += 1; log.warning("funding %s: %s", coin, e)
                if c is None:
                    return None
        return self.funding[coin][1]


# ---------------------------------------------------------------- stocks
def _split_download(df, tickers):
    out = {}
    if df is None or df.empty:
        return out
    if isinstance(df.columns, pd.MultiIndex):
        lvl = 1 if set(tickers) & set(df.columns.get_level_values(1)) else 0
        for t in tickers:
            try:
                sub = df.xs(t, axis=1, level=lvl).copy()
            except KeyError:
                continue
            sub.columns = [c.lower() for c in sub.columns]
            sub = sub[["open", "high", "low", "close", "volume"]].dropna(subset=["close"])
            if not sub.empty:
                out[t] = sub
    else:
        sub = df.copy(); sub.columns = [c.lower() for c in sub.columns]
        out[tickers[0]] = sub[["open", "high", "low", "close", "volume"]].dropna(subset=["close"])
    return out


class StockData:
    def __init__(self, universe):
        import yfinance as yf
        self.yf = yf
        self.universe = sorted(set(universe))
        self.daily = {}       # sym -> df (completed sessions only, excl. today)
        self.intra = {}       # sym -> 1m df (last ~5 sessions, completed bars)
        self.last = {}        # sym -> (price, ts)
        self.daily_day = None
        self.warm_day = None
        self.last_intra_fetch = 0
        self.errors = 0

    def refresh_daily(self, force=False):
        today = now_et().date()
        if self.daily_day == today and not force:
            return
        try:
            df = self.yf.download(self.universe, period="1y", interval="1d", progress=False,
                                  auto_adjust=True, group_by="column", threads=True)
            d = _split_download(df, self.universe)
            for k, v in d.items():
                v.index = pd.to_datetime(v.index).tz_localize(None) if v.index.tz is None else v.index.tz_convert(ET).tz_localize(None)
                v = v[v.index.date < today]
                self.daily[k] = v
            self.daily_day = today
            log.info("daily bars refreshed for %d symbols", len(d))
        except Exception as e:
            self.errors += 1; log.warning("daily refresh failed: %s", e)

    def refresh_intraday(self, min_gap=50):
        if time.time() - self.last_intra_fetch < min_gap:
            return
        today = now_et().date()
        period = "5d" if self.warm_day != today else "1d"
        try:
            df = self.yf.download(self.universe, period=period, interval="1m", progress=False,
                                  auto_adjust=False, prepost=False, group_by="column", threads=True)
            d = _split_download(df, self.universe)
            cutoff = pd.Timestamp(now_et()) - pd.Timedelta(minutes=1)
            for k, v in d.items():
                v.index = v.index.tz_convert(ET)
                if len(v):
                    self.last[k] = (float(v["close"].iloc[-1]), v.index[-1])
                v = v[v.index <= cutoff]  # completed bars only
                if period == "1d" and k in self.intra:
                    old = self.intra[k]
                    v = pd.concat([old[old.index.date < today], v])
                    v = v[~v.index.duplicated(keep="last")]
                self.intra[k] = v
            if period == "5d" and d:
                self.warm_day = today
            self.last_intra_fetch = time.time()
        except Exception as e:
            self.errors += 1; log.warning("intraday refresh failed: %s", e)

    def price(self, sym):
        p = self.last.get(sym)
        return p[0] if p else None

    def price_age_sec(self, sym):
        p = self.last.get(sym)
        if not p:
            return None
        return (pd.Timestamp(now_et()) - p[1]).total_seconds()

    def bars(self, sym, tf="1m", today_only=False):
        df = self.intra.get(sym)
        if df is None or df.empty:
            return None
        if today_only:
            df = df[df.index.date == now_et().date()]
        if tf == "1m":
            return df
        from .indicators import resample
        rule = {"5m": "5min", "15m": "15min", "30m": "30min", "1h": "60min"}[tf]
        # resample per session so bars never straddle overnight gaps
        r = resample(df, rule)
        # drop the last resampled bar if it is not yet complete
        if len(r):
            step = pd.Timedelta(rule)
            if r.index[-1] + step > pd.Timestamp(now_et()):
                r = r.iloc[:-1]
        return r


# ---------------------------------------------------------------- options
def bs_price(S, K, T, sigma, cp, r=RISK_FREE):
    T = max(T, 1e-6); sigma = max(sigma, 1e-4)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if cp == "C":
        return S * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
    return K * math.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)


def bs_delta(S, K, T, sigma, cp, r=RISK_FREE):
    T = max(T, 1e-6); sigma = max(sigma, 1e-4)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return norm.cdf(d1) if cp == "C" else norm.cdf(d1) - 1


def implied_vol(price, S, K, T, cp):
    from scipy.optimize import brentq
    intrinsic = max(0.0, S - K) if cp == "C" else max(0.0, K - S)
    if price <= intrinsic + 1e-4:
        return np.nan
    try:
        return brentq(lambda v: bs_price(S, K, T, v, cp) - price, 0.01, 5.0, xtol=1e-5)
    except Exception:
        return np.nan


def occ_symbol(und, expiry: dt.date, cp, strike):
    return f"{und}{expiry.strftime('%y%m%d')}{cp}{int(round(strike * 1000)):08d}"


class OptionData:
    """Chains from Yahoo (IV smile + quoted spread). Prices = Black-Scholes on the live underlying with the chain's
    interpolated IV, +/- the contract's quoted half-spread. This avoids trading against stale (~15 min delayed) quotes."""

    def __init__(self, stock_data: StockData):
        import yfinance as yf
        self.yf = yf
        self.sd = stock_data
        self.chains = {}  # (und, expiry) -> (fetched_at, calls_df, puts_df)
        self.expiries = {}
        self.lag = {}
        self.errors = 0

    def expiry_list(self, und):
        c = self.expiries.get(und)
        if c is None or time.time() - c[0] > 3600:
            try:
                ex = [dt.date.fromisoformat(x) for x in self.yf.Ticker(und).options]
                self.expiries[und] = (time.time(), ex)
            except Exception as e:
                self.errors += 1; log.warning("expiries %s: %s", und, e)
                if c is None:
                    return []
        return self.expiries[und][1]

    def nearest_expiry(self, und, min_date=None):
        min_date = min_date or now_et().date()
        ex = [e for e in self.expiry_list(und) if e >= min_date]
        return ex[0] if ex else None

    def chain(self, und, expiry, max_age=150):
        key = (und, expiry)
        c = self.chains.get(key)
        if c is None or time.time() - c[0] > max_age:
            try:
                ch = self.yf.Ticker(und).option_chain(expiry.isoformat())
                calls = ch.calls[["contractSymbol", "strike", "bid", "ask", "lastPrice", "impliedVolatility", "volume", "openInterest"]].copy()
                puts = ch.puts[["contractSymbol", "strike", "bid", "ask", "lastPrice", "impliedVolatility", "volume", "openInterest"]].copy()
                S = self.sd.price(und)
                T = self.time_to_expiry(expiry)
                # Estimate quote time from the latest trade among near-the-money contracts. If Yahoo's chain is
                # delayed, invert IV with the underlying price *at that time* (from our 1m bars), not the live one.
                lag = None
                try:
                    ltd = pd.to_datetime(ch.calls["lastTradeDate"], utc=True).dt.tz_convert(ET)
                    near = (ch.calls["strike"] - S).abs() / S < 0.02 if S else ltd.notna()
                    qt = ltd[near].max()
                    lag = (pd.Timestamp(now_et()) - qt).total_seconds()
                    bars = self.sd.intra.get(und)
                    if 60 < lag < 3600 and bars is not None and len(bars) and qt.date() == now_et().date():
                        b = bars[bars.index <= qt]
                        if len(b):
                            S = float(b["close"].iloc[-1]); T = T + lag / (365.0 * 24 * 3600)
                except Exception:
                    pass
                self.lag[und] = lag
                for df, cp in ((calls, "C"), (puts, "P")):
                    df["iv_inv"] = [implied_vol(0.5 * (b + a), S, k, T, cp) if (S and b > 0 and a > 0) else np.nan
                                    for b, a, k in zip(df["bid"], df["ask"], df["strike"])]
                self.chains[key] = (time.time(), calls, puts)
            except Exception as e:
                self.errors += 1; log.warning("chain %s %s: %s", und, expiry, e)
                if c is None:
                    return None
        return self.chains[key]

    def strikes(self, und, expiry):
        c = self.chain(und, expiry)
        if not c:
            return []
        return sorted(set(c[1]["strike"]).intersection(set(c[2]["strike"])))

    def _iv_and_spread(self, und, expiry, cp, strike, S):
        c = self.chain(und, expiry)
        if not c:
            return None, None
        df = c[1] if cp == "C" else c[2]
        # IV smile: our own IV inverted from Yahoo's bid/ask mid (same time-to-expiry convention as our pricer);
        # falls back to Yahoo's published IV. Linear interpolation across strikes.
        col = "impliedVolatility"
        nm = df[((df["strike"] - S).abs() / S < 0.03) & df["iv_inv"].notna() & (df["impliedVolatility"] > 0.03)]
        if len(nm) >= 4 and float(((nm["iv_inv"] / nm["impliedVolatility"]) - 1).abs().median()) < 0.35:
            col = "iv_inv"   # inverted IVs are consistent with Yahoo's -> use them (exact T convention)
        good = df[(df["bid"] > 0) & (df["ask"] > 0) & (df[col] > 0.03) & (df[col] < 3)]
        good = good[(good["strike"] - S).abs() / S < 0.15]
        if good.empty:
            return None, None
        g = good.sort_values("strike")
        iv = float(np.interp(strike, g["strike"], g[col]))
        iv = min(max(iv, 0.05), 2.5)
        row = df[df["strike"] == strike]
        if not row.empty and row["ask"].iloc[0] > 0 and row["bid"].iloc[0] >= 0:
            spread = float(row["ask"].iloc[0] - row["bid"].iloc[0])
        else:
            spread = None
        return iv, spread

    def time_to_expiry(self, expiry):
        exp_dt = dt.datetime.combine(expiry, dt.time(16, 0), ET)
        secs = (exp_dt - now_et()).total_seconds()
        return max(secs, 600) / (365.0 * 24 * 3600)   # floor at 10 minutes

    def quote(self, und, expiry, cp, strike):
        """Returns dict(mid,bid,ask,iv,delta,S) priced off the live underlying."""
        S = self.sd.price(und)
        if S is None:
            return None
        iv, spread = self._iv_and_spread(und, expiry, cp, strike, S)
        if iv is None:
            return None
        T = self.time_to_expiry(expiry)
        mid = bs_price(S, strike, T, iv, cp)
        intrinsic = max(0.0, S - strike) if cp == "C" else max(0.0, strike - S)
        mid = max(mid, intrinsic, 0.01)
        if spread is None or spread <= 0:
            spread = max(0.02, 0.05 * mid)
        spread = min(spread, max(0.05, 0.25 * mid))  # guard against junk quotes
        half = spread / 2
        return {"mid": mid, "bid": max(0.0, mid - half), "ask": mid + half, "iv": iv,
                "delta": bs_delta(S, strike, T, iv, cp), "S": S, "T": T}
