"""Smoke test: data fetch per asset class + option model sanity (read-only, does not touch the live DB)."""
import os, sys, time, datetime as dt
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from desk.data import StockData, CryptoData, OptionData
from desk.config import CRYPTO_COINS, now_et
ok = True
sd = StockData(["SPY", "QQQ", "NVDA", "AMD", "KO", "PEP", "^VIX"])
sd.refresh_daily(); sd.refresh_intraday(min_gap=0)
for s in sd.universe:
    d, i = sd.daily.get(s), sd.intra.get(s)
    print(f"STOCK {s:5s} daily_bars={0 if d is None else len(d):4d} intraday_1m={0 if i is None else len(i):5d} last={sd.price(s)} last_bar={sd.last.get(s, (0, None))[1]}")
    ok &= d is not None and len(d) > 200 and i is not None and len(i) > 300
cd = CryptoData(CRYPTO_COINS)
for c in CRYPTO_COINS:
    t = cd.ticker(c); b = cd.bars(c, "1m")
    print(f"CRYPTO {c:5s} bid={t['bid']} ask={t['ask']} 1m_bars={len(b)} newest={b.index[-1]}")
    ok &= t is not None and len(b) > 200
f = cd.funding_history("BTC"); print("FUNDING BTC (OKX) current=", f["current"], "n_hist=", len(f["hist"]))
print("BOOK IMBALANCE BTC:", round(cd.book_imbalance("BTC"), 3))
od = OptionData(sd)
for und in ["SPY", "QQQ", "NVDA"]:
    ex = od.nearest_expiry(und, now_et().date() + dt.timedelta(days=1))
    S = sd.price(und)
    _, calls, puts = od.chain(und, ex)
    k = min(od.strikes(und, ex), key=lambda x: abs(x - S))
    for cp, df in (("C", calls), ("P", puts)):
        q = od.quote(und, ex, cp, k)
        row = df[df.strike == k].iloc[0]
        print(f"OPTION {und} {ex} {cp}{k} S={S:.2f} model mid={q['mid']:.2f} (bid {q['bid']:.2f}/ask {q['ask']:.2f}, iv {q['iv']:.2f}, delta {q['delta']:.2f}) | Yahoo quote bid {row.bid}/ask {row.ask}")
        ok &= q is not None
print("SMOKE_TEST", "PASS" if ok else "FAIL")
