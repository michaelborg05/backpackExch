"""Point-in-time market context for replay trades: the things a discretionary
reviewer weighs beyond the chart itself.

For each trade (trigger close time T) it uses only 5m bars that CLOSED at or
before T:
  - token and BTC returns over 1h / 4h / 24h and since the 00:00 UTC session open
  - relative strength (token minus market), all signed by trade direction
  - market 4h trend (EMA20 on 4h closes), market = BTC (ETH for BTC's own trades)
  - volatility regime: token / market ATR% percentile vs their own trailing 30 days
  - volume regime: last 1h volume vs trailing 30-day hourly average
  - time: UTC hour, local (Sydney) hour, weekday, session label

    from backtesting.intraday_market_features import add_market_features
    df = add_market_features(trades_df)
"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
from sqlalchemy import create_engine

BARS_PER_H = 12


def load_frame(symbol: str) -> pd.DataFrame:
    load_dotenv()
    eng = create_engine(os.environ["DATABASE_URL_LOCAL"])
    df = pd.read_sql(
        "SELECT open_time, open, high, low, close, volume FROM binance_klines "
        "WHERE symbol=%(s)s AND interval='5' ORDER BY open_time", eng, params={"s": symbol})
    eng.dispose()
    df["close_ts"] = pd.to_datetime(df["open_time"], utc=True) + pd.Timedelta(minutes=5)
    return df.set_index("close_ts")


def symbol_features(df: pd.DataFrame) -> pd.DataFrame:
    """Rolling features indexed by bar close time; every value uses past bars only."""
    c = df["close"]
    out = pd.DataFrame(index=df.index)
    for name, n in (("1h", BARS_PER_H), ("4h", 4 * BARS_PER_H), ("24h", 24 * BARS_PER_H)):
        out[f"ret_{name}"] = (c / c.shift(n) - 1) * 100
    # session open = open of the first bar whose OPEN time is on this UTC day
    sess_key = (df.index - pd.Timedelta(minutes=5)).floor("D")
    day_open = df["open"].groupby(sess_key).transform("first")
    out["ret_session"] = (c / day_open - 1) * 100

    prev = c.shift(1)
    tr = np.maximum(df["high"] - df["low"],
                    np.maximum((df["high"] - prev).abs(), (df["low"] - prev).abs()))
    atr_pct = (tr.ewm(alpha=1 / 14, adjust=False).mean() / c) * 100
    out["atr_pct"] = atr_pct
    win = 30 * 24 * BARS_PER_H
    out["atr_pctile_30d"] = atr_pct.rolling(win, min_periods=win // 3).rank(pct=True)

    v1h = df["volume"].rolling(BARS_PER_H).sum()
    out["vol_regime"] = v1h / v1h.rolling(win, min_periods=win // 3).mean()

    # 4h EMA20 trend from 4h closes, forward-filled onto 5m bars (only after the 4h bar closed)
    c4 = c[(df.index.hour % 4 == 0) & (df.index.minute == 0)]
    e4 = c4.ewm(span=20, adjust=False).mean()
    t4 = pd.Series(np.where((c4 > e4) & (e4 > e4.shift(1)), 1,
                            np.where((c4 < e4) & (e4 < e4.shift(1)), -1, 0)), index=c4.index)
    out["trend4h"] = t4.reindex(out.index, method="ffill")
    return out


def _lookup(feat: pd.DataFrame, ts: pd.Series) -> pd.DataFrame:
    """Row of `feat` at the last bar closed at or before each ts."""
    idx = feat.index.searchsorted(pd.DatetimeIndex(ts), side="right") - 1
    rows = feat.iloc[np.clip(idx, 0, None)].reset_index(drop=True)
    rows[idx < 0] = np.nan
    return rows


def add_market_features(trades: pd.DataFrame) -> pd.DataFrame:
    trades = trades.copy()
    trades["ts_dt"] = pd.to_datetime(trades["ts"], utc=True)
    cache = {}

    def feats(sym):
        if sym not in cache:
            cache[sym] = symbol_features(load_frame(sym))
        return cache[sym]

    parts = []
    for sym, g in trades.groupby("symbol"):
        mkt = "ETHUSDT" if sym == "BTCUSDT" else "BTCUSDT"
        tok = _lookup(feats(sym), g["ts_dt"]).add_prefix("tok_")
        mk = _lookup(feats(mkt), g["ts_dt"]).add_prefix("mkt_")
        part = pd.concat([g.reset_index(drop=True), tok, mk], axis=1)
        parts.append(part)
    df = pd.concat(parts, ignore_index=True).sort_values("ts_dt").reset_index(drop=True)

    s = np.where(df["direction"] == "long", 1.0, -1.0)
    for w in ("1h", "4h", "24h", "session"):
        df[f"tok_ret_{w}_dir"] = df[f"tok_ret_{w}"] * s           # + = moving our way
        df[f"mkt_ret_{w}_dir"] = df[f"mkt_ret_{w}"] * s
        df[f"rel_str_{w}_dir"] = (df[f"tok_ret_{w}"] - df[f"mkt_ret_{w}"]) * s
    df["mkt_trend4h_dir"] = df["mkt_trend4h"] * s
    df["tok_trend4h_dir"] = df["tok_trend4h"] * s

    local = df["ts_dt"].dt.tz_convert("Australia/Sydney")
    df["hour_utc"] = df["ts_dt"].dt.hour
    df["hour_local"] = local.dt.hour
    df["weekday"] = df["ts_dt"].dt.weekday
    h = df["hour_utc"]
    df["session"] = np.select([(h >= 0) & (h < 7), (h >= 7) & (h < 13), (h >= 13) & (h < 21)],
                              ["asia", "europe", "us"], "late_us")
    return df
