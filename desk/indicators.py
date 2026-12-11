"""Pure-math indicator helpers (pandas/numpy)."""
import numpy as np
import pandas as pd


def sma(s, n): return s.rolling(n).mean()
def ema(s, n): return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def macd(s, f=12, sl=26, sig=9):
    m = ema(s, f) - ema(s, sl)
    sg = ema(m, sig)
    return m, sg, m - sg


def bollinger(s, n=20, k=2.0):
    m = sma(s, n); sd = s.rolling(n).std()
    return m, m + k * sd, m - k * sd


def atr(df, n=14):
    h, l, c = df["high"], df["low"], df["close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def keltner(df, n=20, k=2.0):
    m = ema(df["close"], n); a = atr(df, n)
    return m, m + k * a, m - k * a


def zscore(s, n):
    return (s - s.rolling(n).mean()) / s.rolling(n).std()


def hurst(x, max_lag=40):
    """Hurst exponent via variance-of-lagged-differences scaling."""
    x = np.asarray(x, dtype=float)
    if len(x) < max_lag * 2:
        return np.nan
    lags = range(2, max_lag)
    tau = [np.std(x[lag:] - x[:-lag]) for lag in lags]
    tau = np.array(tau)
    if np.any(tau <= 0):
        return np.nan
    poly = np.polyfit(np.log(list(lags)), np.log(tau), 1)
    return poly[0]


def ou_fit(x):
    """Fit discrete OU / AR(1): x_t = a + b x_{t-1} + e. Returns (mu, theta, sigma_eq, half_life)."""
    x = np.asarray(x, dtype=float)
    if len(x) < 30:
        return None
    X, Y = x[:-1], x[1:]
    b, a = np.polyfit(X, Y, 1)
    if not (0 < b < 1):
        return None
    resid = Y - (a + b * X)
    mu = a / (1 - b)
    theta = -np.log(b)
    sigma_eq = np.std(resid) / np.sqrt(1 - b * b)
    return mu, theta, sigma_eq, np.log(2) / theta


def kalman_trend(prices, q_level=1e-5, q_slope=1e-7, r=1e-4):
    """Local linear trend Kalman filter on log prices. Returns arrays (level, slope)."""
    y = np.log(np.asarray(prices, dtype=float))
    F = np.array([[1, 1], [0, 1]]); H = np.array([[1, 0]])
    Q = np.diag([q_level, q_slope]); R = np.array([[r]])
    x = np.array([y[0], 0.0]); P = np.eye(2)
    lv, sl = [], []
    for z in y:
        x = F @ x; P = F @ P @ F.T + Q
        S = H @ P @ H.T + R; K = P @ H.T @ np.linalg.inv(S)
        x = x + (K @ (np.array([z]) - H @ x)); P = (np.eye(2) - K @ H) @ P
        lv.append(x[0]); sl.append(x[1])
    return np.array(lv), np.array(sl)


def hedge_ratio(a, b):
    """OLS beta of log(a) on log(b)."""
    la, lb = np.log(np.asarray(a, float)), np.log(np.asarray(b, float))
    beta, alpha = np.polyfit(lb, la, 1)
    return beta, alpha


def vwap_intraday(df):
    """df: 1m bars of today only."""
    tp = (df["high"] + df["low"] + df["close"]) / 3
    v = df["volume"].replace(0, np.nan).fillna(0)
    cv = v.cumsum().replace(0, np.nan)
    return (tp * v).cumsum() / cv


def resample(df, rule):
    if df is None or df.empty:
        return df
    o = df.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    return o.dropna(subset=["close"])
