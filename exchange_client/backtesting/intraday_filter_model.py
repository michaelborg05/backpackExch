"""Can any filter on chart + market + time features pick a profitable subset of
the replay's trades? A cheap upper bound on what an AI grader could add.

    python backtesting/intraday_filter_model.py <trades.csv> [<trades.csv> ...]

Train on trades before --split (default 2026-01-01), test after. Reports, on the
TEST year only: rank correlation of score vs net R, net R by score quintile, and
the top-20% subset. Each input CSV is evaluated on its own.
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from backtesting.intraday_market_features import add_market_features

TARGET = "net_r_bullet_1k"
CAT = ["setup_type", "direction", "pattern", "level_kind", "tp1_kind", "trend_4h", "trend_1h",
       "structure_1h", "liquidity", "session"]
NUM_CHART = ["vol_rel", "rsi14", "dist_vwap_atr", "atr_pct", "rr_tp1", "rr_blended",
             "sl_atr", "tp1_atr", "tp2_atr"]
NUM_MKT = [f"{p}_ret_{w}_dir" for p in ("tok", "mkt") for w in ("1h", "4h", "24h", "session")] + \
          [f"rel_str_{w}_dir" for w in ("1h", "4h", "24h", "session")] + \
          ["mkt_trend4h_dir", "tok_trend4h_dir", "tok_atr_pctile_30d", "mkt_atr_pctile_30d",
           "tok_vol_regime", "mkt_vol_regime", "hour_utc", "hour_local", "weekday"]


def t_stat(x):
    x = np.asarray(x)
    return x.mean() / (x.std(ddof=1) / np.sqrt(len(x))) if len(x) > 2 and x.std() > 0 else 0.0


def evaluate(name, score, test):
    y = test[TARGET].values
    rho = spearmanr(score, y).statistic
    q = pd.qcut(pd.Series(score).rank(method="first"), 5, labels=False)
    print(f"\n  [{name}] test spearman(score, netR) = {rho:+.3f}")
    print("    quintile (0=worst score .. 4=best):  " +
          "  ".join(f"Q{k}: {y[q.values == k].mean():+.3f}R" for k in range(5)))
    top = y[q.values == 4]
    print(f"    top 20%: n={len(top)}  avg net {top.mean():+.3f}R  t={t_stat(top):+.2f}   "
          f"(all test: {y.mean():+.3f}R)")
    return rho, top.mean()


def run(path, split):
    raw = pd.read_csv(path)
    df = add_market_features(raw)
    df["tp2_atr"] = df["tp2_atr"].fillna(0)
    train = df[df["ts_dt"] < split].reset_index(drop=True)
    test = df[df["ts_dt"] >= split].reset_index(drop=True)
    print(f"\n=== {os.path.basename(path)}: {len(train)} train / {len(test)} test trades ===")
    print(f"  train avg net {train[TARGET].mean():+.3f}R | test avg net {test[TARGET].mean():+.3f}R")

    results = {}
    for label, nums in (("chart only", NUM_CHART), ("chart + market + time", NUM_CHART + NUM_MKT)):
        cols = CAT + nums
        pre = ColumnTransformer([
            ("cat", OneHotEncoder(handle_unknown="ignore", min_frequency=30, sparse_output=False), CAT),
            ("num", make_pipeline(StandardScaler()), nums)])
        Xtr = train[cols].copy()
        Xte = test[cols].copy()
        for c in nums:
            med = Xtr[c].median()
            Xtr[c] = Xtr[c].fillna(med)
            Xte[c] = Xte[c].fillna(med)
        for c in CAT:
            Xtr[c] = Xtr[c].astype(str)
            Xte[c] = Xte[c].astype(str)
        ridge = make_pipeline(pre, Ridge(alpha=50.0)).fit(Xtr, train[TARGET])
        results[(label, "ridge")] = evaluate(f"{label} | ridge", ridge.predict(Xte), test)
        gbm = make_pipeline(pre, HistGradientBoostingRegressor(
            max_depth=3, learning_rate=0.03, max_iter=300, min_samples_leaf=100,
            l2_regularization=1.0, random_state=0)).fit(Xtr, train[TARGET])
        results[(label, "gbm")] = evaluate(f"{label} | boosted trees", gbm.predict(Xte), test)

    # single-feature check: which market features looked best in TRAIN, and did it hold?
    print("\n  single features: best quintile in train -> same bin in test")
    rows = []
    for c in NUM_MKT:
        if train[c].nunique() < 5:
            continue
        edges = np.unique(np.nanquantile(train[c], [0, .2, .4, .6, .8, 1]))
        if len(edges) < 4:
            continue
        btr = pd.cut(train[c], edges, include_lowest=True)
        g = train.groupby(btr, observed=True)[TARGET].mean()
        best = g.idxmax()
        te = test[(test[c] >= best.left) & (test[c] <= best.right)][TARGET]
        rows.append((c, g.max(), te.mean() if len(te) else np.nan, len(te)))
    for c, tr_r, te_r, n in sorted(rows, key=lambda r: -r[1])[:8]:
        print(f"    {c:<24} train best bin {tr_r:+.3f}R -> test {te_r:+.3f}R (n={n})")
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--split", default="2026-01-01")
    a = ap.parse_args()
    split = pd.Timestamp(a.split, tz="UTC")
    for p in a.paths:
        run(p, split)


if __name__ == "__main__":
    main()
