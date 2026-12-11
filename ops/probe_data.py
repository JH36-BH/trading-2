#!/usr/bin/env python3
"""Check the paper desk's free data sources from this machine. No orders, no keys.

Exit 0 only if every primary source returns usable data:
  Yahoo via yfinance (daily, 1-minute, option chain),
  Coinbase public REST (ticker, candles, L2 book),
  OKX public funding rates.
Fallbacks are printed either way so a blocked primary can be replaced.
"""
import sys, time, datetime as dt
import requests

OK = True
UA = {"User-Agent": "paper-trading-desk/1.0", "Accept": "application/json"}


def check(name, fn):
    global OK
    t0 = time.time()
    try:
        detail = fn()
        print(f"PASS {name} ({time.time()-t0:.1f}s) {detail}", flush=True)
        return True
    except Exception as e:
        OK = False
        print(f"FAIL {name} ({time.time()-t0:.1f}s) {type(e).__name__}: {e}", flush=True)
        return False


def info(name, fn):
    t0 = time.time()
    try:
        detail = fn()
        print(f"INFO {name} ({time.time()-t0:.1f}s) {detail}", flush=True)
    except Exception as e:
        print(f"INFO {name} FAIL ({time.time()-t0:.1f}s) {type(e).__name__}: {e}", flush=True)


def yf_daily():
    import yfinance as yf
    df = yf.download(["SPY", "NVDA", "AMD", "^VIX"], period="1y", interval="1d",
                     progress=False, auto_adjust=True, threads=False)
    if df is None or df.empty:
        raise RuntimeError("empty daily frame")
    return f"rows={len(df)} cols={len(df.columns)}"


def yf_intra():
    import yfinance as yf
    df = yf.download(["SPY", "NVDA", "QQQ"], period="5d", interval="1m",
                     progress=False, auto_adjust=False, prepost=False, threads=False)
    if df is None or len(df) < 100:
        raise RuntimeError(f"too few 1m rows: {0 if df is None else len(df)}")
    return f"rows={len(df)}"


def yf_options():
    import yfinance as yf
    tk = yf.Ticker("SPY")
    exps = list(tk.options or [])
    if not exps:
        raise RuntimeError("no SPY expirations")
    today = dt.date.today()
    fut = [e for e in exps if dt.date.fromisoformat(e) >= today] or exps
    ch = tk.option_chain(fut[0])
    if ch.calls.empty or ch.puts.empty:
        raise RuntimeError("empty chain")
    row = ch.calls.iloc[0]
    return f"expiry={fut[0]} calls={len(ch.calls)} puts={len(ch.puts)} bid={row.get('bid')} ask={row.get('ask')}"


def cb_ticker():
    r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", headers=UA, timeout=20)
    r.raise_for_status()
    t = r.json()
    bid, ask = float(t["bid"]), float(t["ask"])
    if ask < bid or bid <= 0:
        raise RuntimeError(t)
    return f"bid={bid} ask={ask}"


def cb_candles():
    r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                     params={"granularity": 60}, headers=UA, timeout=20)
    r.raise_for_status()
    raw = r.json()
    if len(raw) < 50:
        raise RuntimeError(f"candles={len(raw)}")
    return f"n={len(raw)}"


def cb_book():
    r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/book",
                     params={"level": 2}, headers=UA, timeout=20)
    r.raise_for_status()
    b = r.json()
    if not b.get("bids") or not b.get("asks"):
        raise RuntimeError("empty book")
    return f"bids={len(b['bids'])} asks={len(b['asks'])}"


def okx_funding():
    r = requests.get("https://www.okx.com/api/v5/public/funding-rate",
                     params={"instId": "BTC-USDT-SWAP"}, headers=UA, timeout=20)
    r.raise_for_status()
    cur = float(r.json()["data"][0]["fundingRate"])
    h = requests.get("https://www.okx.com/api/v5/public/funding-rate-history",
                     params={"instId": "BTC-USDT-SWAP", "limit": 30}, headers=UA, timeout=20)
    h.raise_for_status()
    hist = h.json()["data"]
    if len(hist) < 10:
        raise RuntimeError(f"hist={len(hist)}")
    return f"current={cur} hist={len(hist)}"


def yahoo_chart():
    r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/SPY",
                     params={"interval": "1m", "range": "1d"},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    n = len(res.get("timestamp") or [])
    if n < 50:
        raise RuntimeError(f"bars={n}")
    return f"1m bars={n}"


def kraken():
    r = requests.get("https://api.kraken.com/0/public/Ticker", params={"pair": "XBTUSD"}, timeout=20)
    r.raise_for_status()
    err = r.json().get("error")
    if err:
        raise RuntimeError(err)
    o = requests.get("https://api.kraken.com/0/public/OHLC", params={"pair": "XBTUSD", "interval": 1}, timeout=20)
    o.raise_for_status()
    rows = list(o.json()["result"].values())
    n = len(rows[0]) if rows else 0
    return f"ohlc={n}"


def runner_ip():
    r = requests.get("https://api.ipify.org", timeout=10)
    r.raise_for_status()
    return r.text.strip()


def main():
    print("primary sources", flush=True)
    info("runner public ip", runner_ip)
    check("yfinance daily SPY/NVDA/AMD/^VIX", yf_daily)
    check("yfinance 1m SPY/NVDA/QQQ", yf_intra)
    check("yfinance SPY option chain", yf_options)
    check("coinbase BTC-USD ticker", cb_ticker)
    check("coinbase BTC-USD 1m candles", cb_candles)
    check("coinbase BTC-USD L2 book", cb_book)
    check("okx BTC-USDT-SWAP funding", okx_funding)
    print("fallback probes (not required)", flush=True)
    info("yahoo chart API SPY 1m", yahoo_chart)
    info("kraken XBTUSD ticker+ohlc", kraken)
    print("DATA_PROBE", "PASS" if OK else "FAIL", flush=True)
    return 0 if OK else 1


if __name__ == "__main__":
    sys.exit(main())
