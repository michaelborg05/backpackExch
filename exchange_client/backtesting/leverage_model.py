"""What leverage does to a trade list: fees, funding, liquidation, compounding.

Two ways to use leverage:
  * fixed_leverage  — margin = whole equity, notional = L x equity. Every % the
                      trade makes or loses is multiplied by L, and so are fees and
                      funding. Liquidation when the adverse move reaches ~1/L - MMR.
  * fixed_risk      — size so that hitting the stop loses r% of equity. The
                      exchange leverage setting is only the margin needed for that
                      size (notional/equity = r / stop%). Results in R are unchanged.
"""
import numpy as np
import pandas as pd
from sqlalchemy import text

from candle_pattern_lab import FEE_RT, engine

MMR = 0.005  # maintenance margin ratio (Binance/Backpack majors ~0.4-0.5% at small size)


def funding_costs(tr):
    """Funding paid as % of notional for each trade (positive = cost). Longs pay a
    positive rate, shorts receive it. Missing symbols -> 0."""
    with engine().connect() as c:
        f = pd.read_sql(text("SELECT symbol, funding_time, rate FROM binance_funding"), c)
    out = np.zeros(len(tr))
    for sym, g in tr.groupby("symbol"):
        fs = f[f.symbol == sym].sort_values("funding_time")
        if fs.empty:
            continue
        ft = fs.funding_time.values.astype("datetime64[ns]")
        cum = np.concatenate([[0], np.cumsum(fs.rate.values)])
        t0 = pd.to_datetime(g.time, utc=True).values.astype("datetime64[ns]")
        t1 = pd.to_datetime(g.exit_time, utc=True).values.astype("datetime64[ns]")
        a = np.searchsorted(ft, t0, side="right")
        b = np.searchsorted(ft, t1, side="right")
        out[tr.index.get_indexer(g.index)] = (cum[b] - cum[a]) * 100 * g.side.values
    return out


def equity_stats(r_eq):
    """r_eq: per-trade return on equity (fraction). Sequential compounding."""
    eq = np.cumprod(1 + np.maximum(r_eq, -1.0))
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    dd = (eq / peak - 1).min()
    ruined = bool((eq <= 0.01).any())
    return dict(final=round(eq[-1], 3), maxdd=round(dd * 100, 1), ruined=ruined,
                mean_eq_ret=round(np.mean(r_eq) * 100, 3))


def fixed_leverage(tr, lev, with_funding=True):
    tr = tr.sort_values("time").reset_index(drop=True)
    fund = funding_costs(tr) if with_funding else np.zeros(len(tr))
    per_notional = (tr.gross.values - FEE_RT - fund) / 100
    liq_dist = (1 / lev - MMR) * 100
    liquidated = tr.mae.values >= liq_dist
    r = np.where(liquidated, -1.0, lev * per_notional)
    d = equity_stats(r)
    d.update(lev=lev, liquidations=int(liquidated.sum()),
             funding_mean=round(fund.mean(), 4))
    return d


def fixed_risk(tr, risk_pct_equity, with_funding=True, max_lev=50):
    tr = tr.sort_values("time").reset_index(drop=True)
    fund = funding_costs(tr) if with_funding else np.zeros(len(tr))
    lev = np.minimum(risk_pct_equity / tr.risk_pct.values, max_lev)
    per_notional = (tr.gross.values - FEE_RT - fund) / 100
    liq_dist = (1 / lev - MMR) * 100
    liquidated = tr.mae.values >= liq_dist
    r = np.where(liquidated, -1.0, lev * per_notional)
    d = equity_stats(r)
    d.update(risk=risk_pct_equity, median_lev=round(np.median(lev), 1),
             max_lev_used=round(lev.max(), 1), liquidations=int(liquidated.sum()))
    return d
