"""Daily time-series trend-following, long/flat spot, on the local 1h Binance klines.

    python backtesting/daily_trend_study.py [--cost 0.0007] [--long-short]

Rules are textbook and fixed before running (no tuning):
  R1 tsmom28   long while close > close 28 days ago
  R2 sma50     long while close > SMA(50)
  R3 ema20_100 long while EMA20 > EMA100
  R4 donchian  enter on close > prior 55-day high, exit on close < prior 20-day low
Decision at the daily close (00:00 UTC); position applies from the NEXT day, so
the fill is effectively the next open. Cost per side on notional traded.
Portfolio: equal weight per listed symbol; a symbol's sleeve is cash (0%) while out.
Benchmark: equal-weight buy & hold of the same universe, rebalanced daily.

Pass marks (set before running), each in BOTH halves (split 2024-04-01):
  1. net CAGR > 0   2. Sharpe >= buy&hold Sharpe   3. maxDD <= 60% of buy&hold maxDD
  4. rule Sharpe > buy&hold Sharpe on >= 60% of symbols (full period)
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
from sqlalchemy import create_engine

SPLIT = pd.Timestamp("2024-04-01", tz="UTC")


def load_daily() -> pd.DataFrame:
    load_dotenv()
    eng = create_engine(os.environ["DATABASE_URL_LOCAL"])
    df = pd.read_sql("SELECT symbol, open_time, close FROM binance_klines WHERE interval='60'", eng)
    eng.dispose()
    df["close_ts"] = pd.to_datetime(df["open_time"], utc=True) + pd.Timedelta(hours=1)
    px = df.pivot_table(index="close_ts", columns="symbol", values="close")
    daily = px.resample("1D", label="left", closed="left").last()   # close at 00:00 UTC
    # drop the in-progress day
    return daily.iloc[:-1]


def signals(px: pd.DataFrame, rule: str) -> pd.DataFrame:
    if rule == "tsmom28":
        s = px > px.shift(28)
    elif rule == "sma50":
        s = px > px.rolling(50).mean()
    elif rule == "ema20_100":
        s = px.ewm(span=20, adjust=False).mean() > px.ewm(span=100, adjust=False).mean()
    elif rule == "donchian":
        hi = px.rolling(55).max().shift(1)
        lo = px.rolling(20).min().shift(1)
        s = pd.DataFrame(np.nan, index=px.index, columns=px.columns)
        s[px > hi] = 1.0
        s[px < lo] = 0.0
        s = s.ffill().fillna(0.0).astype(bool)
    else:
        raise ValueError(rule)
    warm = px.notna().cumsum() >= 101           # same warm-up for every rule
    return (s & warm).astype(float)


def portfolio(px, pos, cost, long_short=False):
    ret = px.pct_change().fillna(0.0)
    listed = (px.notna() & (px.notna().cumsum() >= 101)).astype(float)
    if long_short:
        pos = pos * 2 - 1
    pos = pos * listed
    w = pos.div(listed.sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)
    w_prev = w.shift(1).fillna(0.0)             # decided yesterday, earns today
    gross = (w_prev * ret).sum(axis=1)
    turnover = w_prev.diff().abs().sum(axis=1).fillna(0.0)
    return gross - turnover * cost, w_prev


def stats(r: pd.Series) -> dict:
    r = r[r.index >= r.ne(0).idxmax()]
    eq = (1 + r).cumprod()
    yrs = len(r) / 365
    cagr = eq.iloc[-1] ** (1 / yrs) - 1 if yrs > 0 else np.nan
    vol = r.std() * np.sqrt(365)
    sharpe = r.mean() * 365 / vol if vol > 0 else np.nan
    dd = (eq / eq.cummax() - 1).min()
    return {"cagr": cagr * 100, "vol": vol * 100, "sharpe": sharpe, "maxdd": dd * 100}


def fmt(name, s, extra=""):
    return (f"  {name:<12} CAGR {s['cagr']:+7.1f}%  vol {s['vol']:5.1f}%  Sharpe {s['sharpe']:+5.2f}  "
            f"maxDD {s['maxdd']:6.1f}%{extra}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=0.0007, help="per side, fraction of notional")
    ap.add_argument("--long-short", action="store_true", help="short instead of flat (perps; funding ignored)")
    a = ap.parse_args()
    px = load_daily()
    print(f"{px.shape[1]} symbols, {px.index[0]:%Y-%m-%d} -> {px.index[-1]:%Y-%m-%d}, cost {a.cost * 100:.2f}%/side"
          f"{' LONG/SHORT' if a.long_short else ' long/flat'}")
    ones = pd.DataFrame(1.0, index=px.index, columns=px.columns)
    bh, _ = portfolio(px, ones, 0.0)
    halves = {"H1 2021-24": bh.index < SPLIT, "H2 2024-26": bh.index >= SPLIT}
    bh_s = {h: stats(bh[m]) for h, m in halves.items()}

    for h, m in halves.items():
        print(f"\n=== {h} ===")
        print(fmt("buy&hold", bh_s[h]))
        for rule in ("tsmom28", "sma50", "ema20_100", "donchian"):
            r, w = portfolio(px, signals(px, rule), a.cost, a.long_short)
            s = stats(r[m])
            inv = w[m].abs().sum(axis=1).mean() * 100
            print(fmt(rule, s, f"  invested {inv:4.0f}%"))

    print("\n=== Pass marks ===")
    for rule in ("tsmom28", "sma50", "ema20_100", "donchian"):
        sig = signals(px, rule)
        r, _ = portfolio(px, sig, a.cost, a.long_short)
        marks = []
        for h, m in halves.items():
            s = stats(r[m])
            marks.append((s["cagr"] > 0, s["sharpe"] >= bh_s[h]["sharpe"],
                          s["maxdd"] >= 0.6 * bh_s[h]["maxdd"]))
        wins = 0
        for c in px.columns:
            one = px[[c]]
            rr, _ = portfolio(one, signals(one, rule), a.cost, a.long_short)
            bb, _ = portfolio(one, pd.DataFrame(1.0, index=one.index, columns=[c]), 0.0)
            wins += stats(rr)["sharpe"] > stats(bb)["sharpe"]
        breadth = wins / px.shape[1]
        ok = all(all(x) for x in marks) and breadth >= 0.6
        lab = lambda t: "".join("Y" if v else "n" for v in t)
        print(f"  {rule:<10} H1[cagr,sharpe,dd]={lab(marks[0])}  H2={lab(marks[1])}  "
              f"symbols beating B&H Sharpe {wins}/{px.shape[1]}  -> {'PASS' if ok else 'FAIL'}")


if __name__ == "__main__":
    main()
