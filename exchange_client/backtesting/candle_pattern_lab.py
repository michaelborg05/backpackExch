"""Candle-pattern research lab (spinning top after a direction change, + context).

Library used by the 1h research sweeps. Raw OHLCV comes from the local
`binance_klines` table (Tools/download_binance_klines.py).

Conventions
  * entry at the signal candle's CLOSE (taker); fees FEE_RT round trip
  * a bar touching both SL and TP is a LOSS (conservative)
  * one position at a time per symbol; time exit at the close after max_hold bars
"""
import os

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine

FEE_RT = 0.05
SYMBOLS = ["SOLUSDT", "BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT",
           "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT"]

_eng = None


def engine():
    global _eng
    if _eng is None:
        load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
        _eng = create_engine(os.environ["DATABASE_URL_LOCAL"])
    return _eng


def load(symbol, interval="60"):
    df = pd.read_sql(
        "SELECT open_time, open, high, low, close, volume FROM binance_klines "
        "WHERE symbol=%(s)s AND interval=%(i)s ORDER BY open_time",
        engine(), params={"s": symbol, "i": interval})
    return add_features(df)


def resample(df, rule):
    g = df.set_index("open_time").resample(rule, label="left", closed="left")
    out = pd.DataFrame({"open": g.open.first(), "high": g.high.max(), "low": g.low.min(),
                        "close": g.close.last(), "volume": g.volume.sum()}).dropna().reset_index()
    return add_features(out)


def add_features(df):
    c, h, l = df.close, df.high, df.low
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    for n in (20, 50, 200):
        df[f"ema{n}"] = c.ewm(span=n, adjust=False).mean()
    df["vol_ratio"] = df.volume / df.volume.rolling(20).mean().shift(1)
    for n in (20, 50):
        df[f"low{n}"] = l.rolling(n).min().shift(1)
        df[f"high{n}"] = h.rolling(n).max().shift(1)
    df["rsi"] = _rsi(c, 14)
    return df


def _rsi(c, n):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def spinning_top(df, max_body, min_wick):
    o, h, l, c = df.open.values, df.high.values, df.low.values, df.close.values
    rng = h - l
    with np.errstate(divide="ignore", invalid="ignore"):
        body = np.abs(c - o) / rng
        up = (h - np.maximum(o, c)) / rng
        lo = (np.minimum(o, c) - l) / rng
    return (rng > 0) & (body <= max_body) & (up >= min_wick) & (lo >= min_wick)


def pattern(df, prior=1, confirm=2, max_body=0.3, min_wick=0.2, min_atr_rng=0.0):
    """+1 = long setup (bear run -> `confirm` bull candles -> spinning top), -1 mirror."""
    d = np.sign(df.close.values - df.open.values)
    st = spinning_top(df, max_body, min_wick)
    if min_atr_rng:
        st &= (df.high.values - df.low.values) >= min_atr_rng * df.atr.values
    n = len(df)
    bull_new = np.ones(n, bool)
    bear_new = np.ones(n, bool)
    for k in range(1, confirm + 1):
        s = np.roll(d, k)
        bull_new &= s == 1
        bear_new &= s == -1
    bull_old = np.ones(n, bool)
    bear_old = np.ones(n, bool)
    for k in range(confirm + 1, confirm + prior + 1):
        s = np.roll(d, k)
        bear_old &= s == -1
        bull_old &= s == 1
    sig = np.zeros(n, int)
    if prior > 0:
        sig[st & bull_new & bear_old] = 1
        sig[st & bear_new & bull_old] = -1
    else:  # no direction-change condition
        sig[st & bull_new] = 1
        sig[st & bear_new] = -1
    sig[: confirm + prior + 200] = 0
    return sig


def apply_filters(df, sig, trend=None, loc=None, loc_k=1.0, vol=None, rsi=None):
    s = sig.copy()
    c = df.close.values
    long_ok = np.ones(len(df), bool)
    short_ok = np.ones(len(df), bool)
    if trend == "with":      # trade only with the higher trend
        up = (c > df.ema200.values) & (df.ema50.values > df.ema200.values)
        dn = (c < df.ema200.values) & (df.ema50.values < df.ema200.values)
        long_ok &= up
        short_ok &= dn
    elif trend == "against":
        up = (c > df.ema200.values) & (df.ema50.values > df.ema200.values)
        dn = (c < df.ema200.values) & (df.ema50.values < df.ema200.values)
        long_ok &= dn
        short_ok &= up
    elif trend == "ema50":
        long_ok &= c > df.ema50.values
        short_ok &= c < df.ema50.values
    if loc == "near_extreme":  # the old move made a fresh 20-bar extreme just before
        a = df.atr.values
        long_ok &= (df.low.rolling(4).min().values - df.low20.values) <= loc_k * a
        short_ok &= (df.high20.values - df.high.rolling(4).max().values) <= loc_k * a
    if vol == "quiet":
        long_ok &= df.vol_ratio.values < 1.0
        short_ok &= df.vol_ratio.values < 1.0
    elif vol == "loud":
        long_ok &= df.vol_ratio.values >= 1.0
        short_ok &= df.vol_ratio.values >= 1.0
    if rsi == "mid":
        r = df.rsi.values
        long_ok &= (r > 40) & (r < 60)
        short_ok &= (r > 40) & (r < 60)
    s[(s == 1) & ~long_ok] = 0
    s[(s == -1) & ~short_ok] = 0
    return s


def simulate(df, sig, rr=1.5, stop="st", confirm=2, max_hold=48, buf_atr=0.0,
             fade=False, symbol=""):
    o, h, l, c = df.open.values, df.high.values, df.low.values, df.close.values
    a = df.atr.values
    t = df.open_time.values
    n = len(df)
    out = []
    idx = np.nonzero(sig)[0]
    busy_until = -1
    for i in idx:
        if i <= busy_until or i + 1 >= n:
            continue
        s = sig[i] * (-1 if fade else 1)
        e = c[i]
        if stop == "st":
            ref = l[i] if s == 1 else h[i]
        elif stop == "prev":
            ref = l[i - 1] if s == 1 else h[i - 1]
        elif stop == "swing":
            ref = l[i - confirm:i + 1].min() if s == 1 else h[i - confirm:i + 1].max()
        else:  # "atrK"
            k = float(stop[3:])
            ref = e - s * k * a[i]
        sl = ref - s * buf_atr * a[i]
        risk = (e - sl) * s
        if risk <= 0:
            continue
        tp = e + s * rr * risk
        j1 = min(n, i + 1 + max_hold)
        hh, ll = h[i + 1:j1], l[i + 1:j1]
        if s == 1:
            hit_sl, hit_tp = ll <= sl, hh >= tp
        else:
            hit_sl, hit_tp = hh >= sl, ll <= tp
        fs = np.argmax(hit_sl) if hit_sl.any() else 10 ** 9
        ft = np.argmax(hit_tp) if hit_tp.any() else 10 ** 9
        if fs == 10 ** 9 and ft == 10 ** 9:
            j = j1 - 1
            px, why = c[j], "time"
        elif fs <= ft:
            j = i + 1 + fs
            # a bar that opens through the stop fills at its open, not the stop
            px = min(sl, o[j]) if s == 1 else max(sl, o[j])
            why = "sl"
        else:
            j = i + 1 + ft
            px, why = tp, "tp"
        g = (px - e) / e * 100 * s
        # max adverse excursion (% of entry) while open — for liquidation checks
        k = j - i
        mae = ((e - ll[:k].min()) / e * 100) if s == 1 else ((hh[:k].max() - e) / e * 100)
        mae = max(mae, -g, 0.0)
        out.append((symbol, t[i], t[j], s, risk / e * 100, why, j - i, g, mae))
        busy_until = j
    tr = pd.DataFrame(out, columns=["symbol", "time", "exit_time", "side", "risk_pct",
                                    "reason", "bars", "gross", "mae"])
    tr["net"] = tr.gross - FEE_RT
    tr["R"] = tr.gross / tr.risk_pct
    return tr


def summarize(tr, split=None):
    if tr.empty:
        return dict(n=0)
    pos = tr.net[tr.net > 0].sum()
    neg = -tr.net[tr.net <= 0].sum()
    yr = pd.to_datetime(tr.time).dt.year
    by_y = tr.groupby(yr).net.mean()
    by_s = tr.groupby("symbol").net.mean()
    d = dict(n=len(tr), win=round((tr.net > 0).mean() * 100, 1),
             risk=round(tr.risk_pct.median(), 2), gross=round(tr.gross.mean(), 3),
             net=round(tr.net.mean(), 3), R=round(tr.R.mean(), 3),
             pf=round(pos / neg, 2) if neg > 0 else np.inf,
             yrs_pos=f"{(by_y > 0).sum()}/{len(by_y)}",
             syms_pos=f"{(by_s > 0).sum()}/{len(by_s)}")
    if split is not None:
        tt = pd.to_datetime(tr.time)
        tt = tt.dt.tz_localize("UTC") if tt.dt.tz is None else tt
        a, b = tr[tt < split], tr[tt >= split]
        d["disc"] = round(a.net.mean(), 3) if len(a) else np.nan
        d["hold"] = round(b.net.mean(), 3) if len(b) else np.nan
        d["n_hold"] = len(b)
    return d


def random_null(dfs, n_per_sym, sim_kwargs, draws=100, seed=0):
    """Mean net/trade of random entries (random bars, random side) with the same exits."""
    rng = np.random.default_rng(seed)
    res = []
    for _ in range(draws):
        trs = []
        for sym, df in dfs.items():
            k = n_per_sym.get(sym, 0)
            if not k:
                continue
            s = np.zeros(len(df), int)
            ix = rng.choice(np.arange(250, len(df) - 1), size=k, replace=False)
            s[ix] = rng.choice([-1, 1], size=k)
            trs.append(simulate(df, s, symbol=sym, **sim_kwargs))
        res.append(pd.concat(trs).net.mean())
    return np.array(res)
