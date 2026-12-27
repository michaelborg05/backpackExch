"""Delta-neutral funding carry on Backpack: long spot + short perp, collect funding.

    python backtesting/funding_carry_study.py [--cost-mult 2]

Data: `backpack_funding` (Tools/download_backpack_funding.py), hourly rates,
+ = longs pay shorts, so the short-perp leg RECEIVES +rate x notional.

Capital per $1 notional = $1 spot + $0.5 perp margin (2x) = $1.5.
Costs: each entry or exit = 2 legs x (fee + spread) of notional.

Strategies (rules fixed before running; nothing is tuned):
  S1 always-on, equal weight across every symbol with data
  S2 per symbol: enter when trailing-7d funding APR > 10%, exit when it drops < 0
  S3 weekly: hold the 5 symbols with the highest trailing-7d funding APR
Signals use funding up to the decision hour only; returns accrue from the next hour.

Pass marks (set before running), on the TEST half (2026): net return on capital
> 5%/yr, >= 75% of months positive, worst month > -1%.
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
from sqlalchemy import create_engine

FEE = 0.00025          # measured VIP taker fee per leg
SPREAD = 0.0002        # spread + slippage per leg at ~$1k
CAPITAL_PER_NOTIONAL = 1.5
SPLIT = pd.Timestamp("2026-01-01", tz="UTC")


def load() -> pd.DataFrame:
    load_dotenv()
    eng = create_engine(os.environ["DATABASE_URL_LOCAL"])
    df = pd.read_sql("SELECT symbol, funding_time, rate FROM backpack_funding", eng)
    eng.dispose()
    df["funding_time"] = pd.to_datetime(df["funding_time"], utc=True)
    # hourly grid; older 8h-interval rows are spread across their hours so APR maths is uniform
    w = df.pivot_table(index="funding_time", columns="symbol", values="rate", aggfunc="sum")
    w = w.resample("1h").sum(min_count=1)
    # listed from the first funding row on; empty hours inside that span (8h-interval era)
    # are zero funding, not "not listed" -- otherwise weights flicker and fake turnover
    listed = w.notna().cummax()
    return w.fillna(0.0).where(listed)


def trailing_apr(w: pd.DataFrame, hours: int = 168) -> pd.DataFrame:
    return w.rolling(hours, min_periods=hours).sum() * (8760 / hours)


def simulate(w: pd.DataFrame, weights: pd.DataFrame, leg_cost: float) -> pd.Series:
    """Hourly portfolio return on CAPITAL. weights = target notional fraction per symbol,
    decided at each hour's close and applied to the NEXT hour's funding."""
    wt = weights.shift(1).fillna(0.0)
    funding = (wt * w.fillna(0.0)).sum(axis=1)
    turnover = wt.diff().abs().sum(axis=1).fillna(wt.abs().sum(axis=1))
    cost = turnover * 2 * leg_cost          # spot leg + perp leg
    return (funding - cost) / CAPITAL_PER_NOTIONAL


def s1_always_on(w):
    avail = w.notna().astype(float)
    return avail.div(avail.sum(axis=1).replace(0, np.nan), axis=0).fillna(0)


def s2_threshold(w, enter=0.10, exit_=0.0):
    apr = trailing_apr(w)
    state = pd.DataFrame(0.0, index=w.index, columns=w.columns)
    for c in w.columns:
        on, col = False, []
        for v in apr[c].values:
            if not on and v > enter:
                on = True
            elif on and (np.isnan(v) or v < exit_):
                on = False
            col.append(1.0 if on else 0.0)
        state[c] = col
    n = state.sum(axis=1)
    return state.div(n.replace(0, np.nan), axis=0).fillna(0)


def s3_top_k(w, k=5):
    apr = trailing_apr(w)
    weekly = apr[apr.index.dayofweek.isin([0]) & (apr.index.hour == 0)]
    sel = pd.DataFrame(0.0, index=weekly.index, columns=w.columns)
    for ts, row in weekly.iterrows():
        top = row.dropna().sort_values(ascending=False).head(k)
        top = top[top > 0]
        if len(top):
            sel.loc[ts, top.index] = 1.0 / len(top)
    return sel.reindex(w.index, method="ffill").fillna(0)


def report(name, r: pd.Series):
    r = r[r.index >= r[r != 0].index.min()] if (r != 0).any() else r
    for label, part in (("train 2025", r[r.index < SPLIT]), ("TEST 2026", r[r.index >= SPLIT])):
        if len(part) < 24 * 30:
            print(f"  {name:<22} {label:<10} too short")
            continue
        yrs = len(part) / 8760
        apr = part.sum() / yrs * 100
        m = part.resample("ME").sum() * 100
        print(f"  {name:<22} {label:<10} net {apr:+6.2f}%/yr on capital | months+ {100 * (m > 0).mean():4.0f}% "
              f"| worst month {m.min():+.2f}% | best {m.max():+.2f}%")
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost-mult", type=float, default=1.0)
    a = ap.parse_args()
    leg_cost = (FEE + SPREAD) * a.cost_mult
    w = load()

    print("=== Per-symbol funding (what a short perp receives), annualised ===")
    apr_all = w.sum() / (w.notna().sum() / 8760) * 100
    neg = (w < 0).sum() / w.notna().sum() * 100
    for half, mask in (("2025", w.index < SPLIT), ("2026", w.index >= SPLIT)):
        sub = w[mask]
        a_ = sub.sum() / (sub.notna().sum() / 8760) * 100
        print(f"  {half}: median symbol {a_.median():+.1f}%/yr | BTC {a_.get('BTC', np.nan):+.1f} "
              f"| ETH {a_.get('ETH', np.nan):+.1f} | SOL {a_.get('SOL', np.nan):+.1f}")
    tab = pd.DataFrame({"apr_%": apr_all.round(1), "hours_negative_%": neg.round(0),
                        "first": w.apply(lambda s: s.first_valid_index()).dt.date})
    print(tab.sort_values("apr_%", ascending=False).to_string())

    print(f"\n=== Strategies (leg cost {leg_cost * 100:.3f}%, capital = 1.5x notional) ===")
    for name, wts in (("S1 always-on", s1_always_on(w)), ("S2 >10% enter / <0 exit", s2_threshold(w)),
                      ("S3 top-5 weekly", s3_top_k(w))):
        report(name, simulate(w, wts, leg_cost))


if __name__ == "__main__":
    main()
