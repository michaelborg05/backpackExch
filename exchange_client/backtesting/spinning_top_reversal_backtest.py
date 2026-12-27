"""Spinning-top continuation after a direction change — 5m research backtest.

Setup (long; short is the mirror):
  1. a run of >= PRIOR bearish candles (the old direction)
  2. direction flips: CONFIRM consecutive bullish candles (the new direction)
  3. the next candle is a spinning top (small body, wicks on both sides)
  -> buy at the spinning top's close, SL just below its low, TP = RR x risk.

Fills: entry at the spinning top close (taker). A bar that touches both SL and
TP counts as a LOSS (we can't see the order inside a 5m bar), and those bars are
counted so the bias is visible. One position at a time.

    python backtesting/spinning_top_reversal_backtest.py
"""
import itertools
import os
import sys

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine

FEE_RT = 0.05  # % round trip: measured 0.025% taker each side (VIP5)


def load(symbol="SOLUSDT", interval="5"):
    load_dotenv()
    eng = create_engine(os.environ["DATABASE_URL_LOCAL"])
    df = pd.read_sql(
        "SELECT open_time, open, high, low, close FROM binance_klines "
        "WHERE symbol=%(s)s AND interval=%(i)s ORDER BY open_time",
        eng, params={"s": symbol, "i": interval})
    return df


def is_spinning_top(o, h, l, c, max_body, min_wick):
    rng = h - l
    body = np.abs(c - o)
    upper = h - np.maximum(o, c)
    lower = np.minimum(o, c) - l
    with np.errstate(divide="ignore", invalid="ignore"):
        ok = (rng > 0) & (body / rng <= max_body) \
            & (upper / rng >= min_wick) & (lower / rng >= min_wick)
    return ok


def signals(df, prior, confirm, max_body, min_wick, min_range_pct):
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    d = np.sign(c - o)  # +1 bull, -1 bear, 0 flat
    st = is_spinning_top(o, h, l, c, max_body, min_wick)
    st &= (h - l) / c * 100 >= min_range_pct
    n = len(df)
    sig = np.zeros(n, dtype=int)
    need = prior + confirm
    for i in range(need, n):
        if not st[i]:
            continue
        new = d[i - confirm:i]
        old = d[i - need:i - confirm]
        if (new == 1).all() and (old == -1).all():
            sig[i] = 1
        elif (new == -1).all() and (old == 1).all():
            sig[i] = -1
    return sig


def simulate(df, sig, rr, sl_buf_pct, max_hold=288):
    h, l, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    t = df["open_time"].to_numpy()
    trades = []
    i, n = 0, len(df)
    while i < n:
        s = sig[i]
        if s == 0:
            i += 1
            continue
        entry = c[i]
        if s == 1:
            sl = l[i] * (1 - sl_buf_pct / 100)
            risk = entry - sl
            tp = entry + rr * risk
        else:
            sl = h[i] * (1 + sl_buf_pct / 100)
            risk = sl - entry
            tp = entry - rr * risk
        if risk <= 0:
            i += 1
            continue
        exit_px, reason, both = None, None, False
        j = i + 1
        while j < n and j <= i + max_hold:
            hit_sl = l[j] <= sl if s == 1 else h[j] >= sl
            hit_tp = h[j] >= tp if s == 1 else l[j] <= tp
            if hit_sl:
                exit_px, reason, both = sl, "sl", hit_tp
                break
            if hit_tp:
                exit_px, reason = tp, "tp"
                break
            j += 1
        if exit_px is None:
            j = min(j, n - 1)
            exit_px, reason = c[j], "time"
        gross = (exit_px - entry) / entry * 100 * s
        trades.append(dict(time=t[i], side=s, entry=entry, risk_pct=risk / entry * 100,
                           reason=reason, ambiguous=both, bars=j - i,
                           gross=gross, net=gross - FEE_RT, R=gross / (risk / entry * 100)))
        i = j + 1
    return pd.DataFrame(trades)


def summarize(tr):
    if tr.empty:
        return dict(n=0)
    wins = tr[tr.net > 0]
    loss = tr[tr.net <= 0]
    q = pd.to_datetime(tr.time, utc=True).dt.tz_localize(None).dt.to_period("Q")
    by_q = tr.groupby(q).net.sum()
    half = len(tr) // 2
    return dict(
        n=len(tr), win=round((tr.reason == "tp").mean() * 100, 1),
        avgR=round(tr.R.mean(), 3), risk=round(tr.risk_pct.median(), 3),
        gross=round(tr.gross.mean(), 4), net=round(tr.net.mean(), 4),
        total_net=round(tr.net.sum(), 1),
        pf=round(wins.net.sum() / -loss.net.sum(), 2) if len(loss) and loss.net.sum() < 0 else np.inf,
        amb=int(tr.ambiguous.sum()),
        h1=round(tr.net.iloc[:half].mean(), 4), h2=round(tr.net.iloc[half:].mean(), 4),
        q_pos=f"{(by_q > 0).sum()}/{len(by_q)}",
        long_net=round(tr[tr.side == 1].net.mean(), 4),
        short_net=round(tr[tr.side == -1].net.mean(), 4),
    )


def main():
    df = load()
    print(f"{len(df)} bars {df.open_time.iloc[0]} -> {df.open_time.iloc[-1]}")
    rows = []
    grid = itertools.product(
        [1, 2, 3],          # prior: bars in the old direction
        [1, 2, 3],          # confirm: bars in the new direction
        [(0.3, 0.2), (0.2, 0.25)],  # (max body/range, min each-wick/range)
        [0.0, 0.15, 0.3],   # min spinning-top range % (fee filter)
        [1.0, 1.5, 2.0],    # RR
    )
    for prior, confirm, (mb, mw), mr, rr in grid:
        sig = signals(df, prior, confirm, mb, mw, mr)
        tr = simulate(df, sig, rr, sl_buf_pct=0.02)
        rows.append(dict(prior=prior, confirm=confirm, body=mb, wick=mw,
                         min_rng=mr, rr=rr, **summarize(tr)))
    res = pd.DataFrame(rows)
    pd.set_option("display.width", 250, "display.max_rows", 500, "display.max_columns", 30)
    out = sys.argv[1] if len(sys.argv) > 1 else "spinning_top_results.csv"
    res.to_csv(out, index=False)

    print("\n=== USER SPEC: prior>=1 flip, 2 confirm, RR 1.5 ===")
    print(res[(res.confirm == 2) & (res.rr == 1.5)].to_string(index=False))
    print("\n=== TOP 15 by net/trade (n>=100) ===")
    print(res[res.n >= 100].sort_values("net", ascending=False).head(15).to_string(index=False))

    # Baseline: same SL/TP geometry on EVERY spinning top, no direction-change
    # condition, trade in the direction of the previous candle.
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    print("\n=== BASELINE: any spinning top, follow previous candle, RR 1.5 ===")
    for mr in [0.0, 0.15, 0.3]:
        st = is_spinning_top(o, h, l, c, 0.3, 0.2) & ((h - l) / c * 100 >= mr)
        prev = np.sign(np.roll(c - o, 1))
        sig = np.where(st, prev, 0).astype(int)
        sig[0] = 0
        print(f"min_rng={mr}", summarize(simulate(df, sig, 1.5, 0.02)))


if __name__ == "__main__":
    main()
