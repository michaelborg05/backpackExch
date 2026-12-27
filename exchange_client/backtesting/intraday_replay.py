"""Replay the 5m intraday engine over local Binance klines (spec §14 step 2).

    python backtesting/intraday_replay.py --symbols DEV
    python backtesting/intraday_replay.py --symbols SOLUSDT,ZECUSDT --control any_candle
    python backtesting/intraday_replay.py --symbols OOS        # run ONCE, with frozen config

Fill model: the trigger closes bar k; entry is at bar k+1's OPEN (re-checked
against the plan: stale / beyond stop / slippage). One open trade per symbol.
Exits use intraday.exits (stop-first when a bar touches stop and target).
Costs are a per-side % of notional, reported for several scenarios.

Controls:
  --control any_candle : setups trigger on any close beyond the zone (pattern not required)
  random null (always) : the same exit geometry (stop/TP/invalidation distances in ATR,
                         direction) at random tradeable bars. If the real setups don't
                         beat this, the setup timing adds nothing.

Data: table binance_klines (Tools/download_binance_klines.py), DATABASE_URL_LOCAL.
"""
import argparse
import csv
import os
import random
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

from intraday.candles import Bar
from intraday.config import IntradayConfig
from intraday.engine import IntradayEngine
from intraday.exits import manage_bar, open_trade, trade_result
from intraday.features import FeatureState
from intraday.gate import ExitPlan, recheck_after_fill, time_block

DEV = ["SOLUSDT", "ZECUSDT", "BTCUSDT", "ETHUSDT"]
# Frozen before any testing (2026-12-27). Do not tune on these.
OOS = ["AVAXUSDT", "LINKUSDT", "DOGEUSDT", "XRPUSDT", "SUIUSDT", "NEARUSDT", "LTCUSDT", "ADAUSDT"]
COSTS = {"bullet_1k": 0.005, "taker_2.5bps": 0.03, "taker_5bps": 0.055}   # % per side incl. spread
PRIMARY_COST = "bullet_1k"


def load_bars(symbol: str, start: datetime, end: datetime) -> list:
    load_dotenv()
    url = os.environ.get("DATABASE_URL_LOCAL")
    if not url or "localhost" not in url:
        sys.exit("DATABASE_URL_LOCAL must point at the local DB")
    eng = create_engine(url)
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT open_time, open, high, low, close, volume FROM binance_klines "
            "WHERE symbol=:s AND interval='5' AND open_time >= :a AND open_time < :b "
            "ORDER BY open_time"), {"s": symbol, "a": start, "b": end}).fetchall()
    eng.dispose()
    return [Bar(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]


def _simulate(bars, cfg, start_idx, plan, direction_fill_check=True):
    """Enter at bars[start_idx].o and manage to the end. Returns (trade, reason)."""
    b = bars[start_idx]
    ok, reason, rr = recheck_after_fill(plan, b.o, cfg)
    if not ok:
        return None, reason
    t = open_trade(plan, b.o, start_idx, b.ts)
    i = start_idx
    while not t.done and i < len(bars):
        manage_bar(t, bars[i], i, cfg)
        i += 1
    if not t.done:
        return None, "end_of_data"
    return t, ""


def run_symbol(args_tuple):
    symbol, start, end, cfg_kw, seed = args_tuple
    cfg = IntradayConfig(**cfg_kw)
    bars = load_bars(symbol, start, end)
    eng = IntradayEngine(symbol, cfg)
    candidates, trades = [], []
    busy_until = -1
    pending = None                        # candidate waiting for next bar's open
    atrs = [None] * len(bars)

    for i, bar in enumerate(bars):
        if pending is not None:
            cand, cand_row = pending
            pending = None
            t, why = _simulate(bars, cfg, i, cand.plan)
            if t is None:
                cand_row["outcome"] = why
            else:
                busy_until = t.fills[-1][3]
                res = {**cand_row, **trade_result(t, 0), "fill": t.fill}
                for name, cps in COSTS.items():
                    r = trade_result(t, cps)
                    res[f"net_r_{name}"] = r["net_r"]
                    res[f"net_pct_{name}"] = r["net_pct"]
                trades.append(res)
                cand_row["outcome"] = "taken"

        cands = eng.on_bar(bar)
        atrs[i] = eng.feats.last.atr if eng.feats.last else None
        for c in cands:
            row = _row(symbol, c, bar)
            free = i >= busy_until and pending is None
            row["outcome"] = c.reject or ("pending" if free else "busy")
            candidates.append(row)
            if c.reject is None and free and i + 1 < len(bars):
                pending = (c, row)

    # random-timing null with the same exit geometry
    rng = random.Random(seed)
    geoms = [(t["direction"], t["sl_atr"], t["tp1_atr"], t["tp2_atr"], t["inv_atr"], t["tp1_fraction"])
             for t in trades]
    null = []
    if geoms:
        eligible = [i for i in range(300, len(bars) - 1)
                    if atrs[i] and time_block(bars[i].close_ts, cfg) is None]
        n_draw = min(len(eligible), 5 * len(geoms))
        busy = -1
        for i in sorted(rng.sample(eligible, n_draw)):
            if i < busy:
                continue
            d, sl, tp1, tp2, inv, frac = rng.choice(geoms)
            a, ref = atrs[i], bars[i].c
            s = 1 if d == "long" else -1
            plan = ExitPlan("random", d, ref, ref - s * sl * a, ref + s * tp1 * a, frac,
                            None if tp2 is None else ref + s * tp2 * a, ref + s * tp1 * a,
                            ref - s * inv * a, sl * a, tp1 / sl, 0.0, "random", None, a)
            t, _ = _simulate(bars, cfg, i + 1, plan)
            if t is None:
                continue
            busy = t.fills[-1][3]
            r = {"symbol": symbol, "setup_type": "random", "direction": d,
                 "ts": bars[i].close_ts.isoformat(), **trade_result(t, 0)}
            for name, cps in COSTS.items():
                r[f"net_r_{name}"] = trade_result(t, cps)["net_r"]
                r[f"net_pct_{name}"] = trade_result(t, cps)["net_pct"]
            null.append(r)

    return symbol, len(bars), candidates, trades, null


def _row(symbol, c, bar) -> dict:
    t, p, ctx = c.trigger, c.plan, c.context
    a = p.atr if p else None
    row = {
        "symbol": symbol, "ts": bar.close_ts.isoformat(), "setup_type": t.setup_type,
        "direction": t.direction, "pattern": t.pattern, "level_kind": t.level_kind,
        "level": t.level, "reject": c.reject,
        "trend_4h": ctx.get("trend_4h"), "trend_1h": ctx.get("trend_1h"),
        "structure_1h": ctx.get("structure_1h"), "vol_rel": ctx.get("vol_rel"),
        "rsi14": ctx.get("rsi14"), "liquidity": ctx.get("liquidity"),
        "dist_vwap_atr": ctx.get("dist_vwap_atr"), "atr_pct": ctx.get("atr_pct"),
    }
    if p:
        s = 1 if p.direction == "long" else -1
        row.update({
            "entry_ref": p.entry_ref, "sl": p.sl_price, "tp1": p.tp1_price, "tp2": p.tp2_price,
            "rr_tp1": p.rr_tp1, "rr_blended": p.rr_blended, "tp1_kind": p.tp1_kind,
            "tp1_fraction": p.tp1_fraction,
            "sl_atr": (p.entry_ref - p.sl_price) * s / a,
            "tp1_atr": (p.tp1_price - p.entry_ref) * s / a,
            "tp2_atr": None if p.tp2_price is None else (p.tp2_price - p.entry_ref) * s / a,
            "inv_atr": (p.entry_ref - p.invalidation_level) * s / a,
        })
    return row


# ── reporting ───────────────────────────────────────────────────────────
def stats(rows, key=f"net_r_{PRIMARY_COST}"):
    if not rows:
        return None
    xs = [r[key] for r in rows]
    wins = [x for x in xs if x > 0]
    losses = [-x for x in xs if x < 0]
    pf = sum(wins) / sum(losses) if losses else float("inf")
    pct_key = key.replace("net_r_", "net_pct_") if key.startswith("net_r_") else "gross_pct"
    pct = [r[pct_key] for r in rows]
    mean = sum(xs) / len(xs)
    sd = (sum((x - mean) ** 2 for x in xs) / (len(xs) - 1)) ** 0.5 if len(xs) > 1 else 0
    tstat = mean / (sd / len(xs) ** 0.5) if sd > 0 else 0
    return {"n": len(xs), "win%": 100 * len(wins) / len(xs), "avgR": mean, "sumR": sum(xs),
            "pf": pf, "avg%": sum(pct) / len(pct), "t": tstat}


def fmt(name, s):
    if s is None:
        return f"  {name:<34} n=0"
    return (f"  {name:<34} n={s['n']:>5}  win={s['win%']:5.1f}%  avgR={s['avgR']:+.3f}  "
            f"sumR={s['sumR']:+8.1f}  PF={s['pf']:.2f}  avg%={s['avg%']:+.4f}  t={s['t']:+.2f}")


def report(trades, null, candidates):
    print("\n=== Candidates by outcome ===")
    by = defaultdict(int)
    for c in candidates:
        by[c["outcome"]] += 1
    for k, v in sorted(by.items(), key=lambda x: -x[1]):
        print(f"  {k:<20} {v}")

    print(f"\n=== Trades (primary cost {PRIMARY_COST}) ===")
    print(fmt("ALL", stats(trades)))
    print(fmt("RANDOM null (same geometry)", stats(null)))
    for name in COSTS:
        print(fmt(f"ALL @ {name}", stats(trades, f"net_r_{name}")))
    print(fmt("ALL gross", stats(trades, "gross_r")))

    def group(label, keyf):
        print(f"\n--- by {label} ---")
        g = defaultdict(list)
        for t in trades:
            g[keyf(t)].append(t)
        for k in sorted(g, key=str):
            print(fmt(str(k), stats(g[k])))

    group("setup x direction", lambda t: f"{t['setup_type']}/{t['direction']}")
    group("symbol", lambda t: t["symbol"])
    group("half-year", lambda t: f"{t['ts'][:4]}H{1 if int(t['ts'][5:7]) <= 6 else 2}")
    group("pattern", lambda t: t["pattern"])
    group("4h alignment", lambda t: "aligned" if (t["trend_4h"] == "up") == (t["direction"] == "long")
          and t["trend_4h"] in ("up", "down") else t["trend_4h"] if t["trend_4h"] in ("flat", "unknown")
          else "against")
    group("exit reason", lambda t: t["exit_reason"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="DEV", help="DEV, OOS or comma list")
    ap.add_argument("--start", default="2024-12-27")
    ap.add_argument("--end", default="2026-12-28")
    ap.add_argument("--control", default="none", choices=["none", "any_candle"])
    ap.add_argument("--setups", default=None, help="comma list to restrict setups")
    ap.add_argument("--set", action="append", default=[], help="config override k=v (repeatable)")
    ap.add_argument("--out", default=None, help="write trades/candidates CSVs with this prefix")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    syms = DEV if args.symbols == "DEV" else OOS if args.symbols == "OOS" else args.symbols.split(",")
    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc)
    cfg_kw = {}
    if args.control == "any_candle":
        cfg_kw["require_pattern"] = False
    if args.setups:
        cfg_kw["enabled_setups"] = tuple(args.setups.split(","))
    defaults = IntradayConfig()
    for kv in args.set:
        k, v = kv.split("=", 1)
        cur = getattr(defaults, k)
        cfg_kw[k] = type(cur)(v) if not isinstance(cur, bool) else v.lower() in ("1", "true", "yes")

    t0 = time.time()
    trades, null, cands = [], [], []
    with ProcessPoolExecutor(max_workers=min(len(syms), os.cpu_count() or 4)) as ex:
        for sym, nbars, c, t, n in ex.map(run_symbol, [(s, start, end, cfg_kw, args.seed) for s in syms]):
            print(f"{sym}: {nbars} bars, {len(c)} candidates, {len(t)} trades, {len(n)} null")
            cands += c
            trades += t
            null += n
    print(f"replay took {time.time() - t0:.0f}s; config overrides: {cfg_kw or 'none'}")
    report(trades, null, cands)

    if args.out:
        for name, rows in (("trades", trades), ("candidates", cands), ("null", null)):
            if not rows:
                continue
            keys = sorted({k for r in rows for k in r})
            with open(f"{args.out}_{name}.csv", "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=keys)
                w.writeheader()
                w.writerows(rows)
        print(f"\nwrote {args.out}_*.csv")


if __name__ == "__main__":
    main()
