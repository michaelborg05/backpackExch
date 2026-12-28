"""Pre-registered daily SMA long/flat test: BTC alone (2017-2020 OOS) and BTC+SOL 50/50 (2021-26).

Rule (frozen before running): at each daily close, hold the coin for the next day if
close > SMA_n(close), else hold USDC. Spot, long/flat, no leverage. Cost 0.07% per switch.
Portfolio = 50/50, rebalanced daily (buy & hold benchmark rebalanced the same way).

Tests:
  A   BTC alone        2017-10-17 -> 2020-12-31   (true out-of-sample; starts after SMA60 warm-up)
  B1  BTC+SOL 50/50    2021-01-01 -> 2023-12-31
  B2  BTC+SOL 50/50    2024-01-01 -> 2026-12-26

Pass marks, per rule (SMA20, SMA50), must hold in A, B1 AND B2:
  1. net CAGR > 0
  2. max drawdown <= half of buy & hold's
  3. every neighbour setting (SMA20: 15,17,20,22,25 / SMA50: 40,45,50,55,60) has net CAGR > 0
Neither passes A -> idea dropped regardless of B.

Data: local binance_klines interval '1D' (Tools/download_binance_klines.py --interval 1D --days 3500).
"""
import os
import sys

import numpy as np
import pandas as pd
from dotenv import dotenv_values
from sqlalchemy import create_engine, text

COST = 0.0007
NEIGHBOURS = {20: [15, 17, 20, 22, 25], 50: [40, 45, 50, 55, 60]}
TESTS = [
    ("A  BTC 2017-10..2020", ["BTCUSDT"], "2017-10-17", "2020-12-31"),
    ("B1 BTC+SOL 2021-23", ["BTCUSDT", "SOLUSDT"], "2021-01-01", "2023-12-31"),
    ("B2 BTC+SOL 2024-26", ["BTCUSDT", "SOLUSDT"], "2024-01-01", "2026-12-26"),
]


def load(symbols):
    env = dotenv_values(os.path.join(os.path.dirname(__file__), "..", ".env"))
    eng = create_engine(env.get("DATABASE_URL_LOCAL") or env["DATABASE_URL"])
    q = text("select symbol, open_time, close from binance_klines "
             "where interval='1D' and symbol = any(:s) order by open_time")
    with eng.connect() as c:
        df = pd.DataFrame(c.execute(q, {"s": list(symbols)}).fetchall(), columns=["symbol", "t", "close"])
    df["close"] = df["close"].astype(float)
    return df.pivot(index="t", columns="symbol", values="close").sort_index()


def sleeve_returns(close: pd.Series, n: int):
    """Daily net return of one long/flat sleeve, and buy & hold. Return on day t uses the
    position decided at close t-1 (no lookahead)."""
    r = close.pct_change()
    pos = (close > close.rolling(n).mean()).astype(float)
    pos[close.rolling(n).mean().isna()] = np.nan
    held = pos.shift(1)
    cost = held.diff().abs() * COST
    return held * r - cost.fillna(0), r, held


def stats(ret: pd.Series):
    ret = ret.dropna()
    eq = (1 + ret).cumprod()
    yrs = len(ret) / 365.0
    cagr = eq.iloc[-1] ** (1 / yrs) - 1
    dd = (eq / eq.cummax() - 1).min()
    sh = ret.mean() / ret.std() * np.sqrt(365) if ret.std() > 0 else 0.0
    return cagr, dd, sh


def run_test(px, syms, start, end, n):
    nets, bhs, switches = [], [], 0
    for s in syms:
        net, bh, held = sleeve_returns(px[s].dropna(), n)
        sl = slice(start, end)
        nets.append(net.loc[sl])
        bhs.append(bh.loc[sl])
        switches += int(held.loc[sl].diff().abs().sum())
    net = pd.concat(nets, axis=1).mean(axis=1)
    bh = pd.concat(bhs, axis=1).mean(axis=1)
    yrs = len(net) / 365.0
    return stats(net), stats(bh), switches / yrs / len(syms)


def main():
    px = load({"BTCUSDT", "SOLUSDT"})
    print(f"data: BTC from {px['BTCUSDT'].first_valid_index():%Y-%m-%d}, "
          f"SOL from {px['SOLUSDT'].first_valid_index():%Y-%m-%d}, to {px.index[-1]:%Y-%m-%d}\n")
    verdict = {}
    for main_n in (20, 50):
        print(f"=== SMA{main_n} ===")
        ok_all = True
        for label, syms, a, b in TESTS:
            (c, d, sh), (bc, bd, bsh), sw = run_test(px, syms, a, b, main_n)
            neigh = {k: run_test(px, syms, a, b, k)[0][0] for k in NEIGHBOURS[main_n]}
            m1, m2, m3 = c > 0, d >= 0.5 * bd, all(v > 0 for v in neigh.values())
            ok = m1 and m2 and m3
            ok_all &= ok
            print(f"{label}: net {c*100:+6.1f}%/yr  maxDD {d*100:6.1f}%  Sharpe {sh:4.2f}  "
                  f"switches/coin/yr {sw:4.1f} | B&H {bc*100:+6.1f}%/yr maxDD {bd*100:6.1f}% Sharpe {bsh:4.2f}")
            print("    neighbours: " + "  ".join(f"SMA{k} {v*100:+.1f}%" for k, v in neigh.items()))
            print(f"    marks: CAGR>0 {'PASS' if m1 else 'FAIL'} | DD<=half B&H {'PASS' if m2 else 'FAIL'} "
                  f"| neighbours>0 {'PASS' if m3 else 'FAIL'}  => {'PASS' if ok else 'FAIL'}")
        verdict[main_n] = ok_all
        print(f"SMA{main_n} overall: {'PASS' if ok_all else 'FAIL'}\n")
    return 0 if any(verdict.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
