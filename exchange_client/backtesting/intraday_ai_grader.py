"""Offline AI grading of replay setups (spec §10), via the Message Batches API.

    python backtesting/intraday_ai_grader.py submit <trades.csv> --n 1000
    python backtesting/intraday_ai_grader.py collect <batch_id>

Every prompt is ANONYMISED: no symbol, no date, prices rebased so the entry is
100.00. The model sees the chart (5m/1h/4h candles), the plan, the market (BTC)
context, time of day and volatility regime, and grades A/B/C. Grades are then
compared with each trade's real outcome. Only test-year trades are sampled.

State (sample + batch id) is written next to the trades CSV.
"""
import argparse
import json
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from dotenv import load_dotenv

from backtesting.intraday_market_features import add_market_features, load_frame

MODEL = "claude-haiku-5-5"
TARGET = "net_r_bullet_1k"

SYSTEM = """You are a disciplined intraday crypto trading reviewer grading 5-minute chart setups \
for a perpetual-futures bot.

Each setup has already passed hard rules computed by code (a confirmed candle close at a level, \
stop beyond the trigger candle, targets at the next levels, reward:risk >= 2 blended). Those \
rules are final; do not recompute or second-guess the arithmetic. Your job is judgment across \
the soft factors a good discretionary trader weighs:
- higher-timeframe trend and structure (1h/4h) vs the trade direction
- what the overall market (BTC) is doing right now, and the coin's relative strength vs it
- momentum and volume behind the trigger, and whether the move is extended
- obstacles between entry and target, and how clean the level is
- time of day / session liquidity and the volatility regime

The data is anonymised: prices are rebased so the entry is 100.00, and the symbol and date are \
hidden. Judge only what is shown.

Grades: A = high-quality, take full size. B = acceptable, take half size. C = skip. Be \
conservative: most setups should not be A. Reply with JSON only, matching the schema."""

SCHEMA = {
    "type": "object",
    "properties": {
        "grade": {"type": "string", "enum": ["A", "B", "C"]},
        "take": {"type": "boolean"},
        "confidence": {"type": "number"},
        "key_reasons": {"type": "array", "items": {"type": "string"}},
        "conflicts": {"type": "array", "items": {"type": "string"}},
        "one_line_summary": {"type": "string"},
    },
    "required": ["grade", "take", "confidence", "key_reasons", "conflicts", "one_line_summary"],
    "additionalProperties": False,
}


def _r(x, nd=2):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), nd)


def _candles(frame: pd.DataFrame, ts, minutes: int, n: int, ref: float) -> list:
    """Last n CLOSED candles of `minutes` width at or before ts, rebased to ref=100."""
    hist = frame.loc[:ts]
    if minutes > 5:
        hist = hist.tail(n * (minutes // 5) + minutes // 5)
        agg = hist.resample(f"{minutes}min", label="right", closed="right").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
        agg = agg[agg.index <= ts]
        hist = agg
    hist = hist.tail(n)
    vmean = hist["volume"].mean() or 1.0
    k = 100.0 / ref
    return [[round(o * k, 3), round(h * k, 3), round(l * k, 3), round(c * k, 3), round(v / vmean, 2)]
            for o, h, l, c, v in hist[["open", "high", "low", "close", "volume"]].itertuples(index=False)]


def build_payload(row, frames) -> dict:
    ts = row["ts_dt"]
    f = frames[row["symbol"]]
    ref = float(row["entry_ref"])
    k = 100.0 / ref
    return {
        "setup_type": row["setup_type"], "direction": row["direction"],
        "trigger_pattern": row["pattern"], "level_type": row["level_kind"],
        "plan": {"entry": 100.0, "stop": _r(row["sl"] * k, 3), "tp1": _r(row["tp1"] * k, 3),
                 "tp2": _r(row["tp2"] * k, 3) if pd.notna(row["tp2"]) else None,
                 "tp1_target_type": row["tp1_kind"], "rr_tp1": _r(row["rr_tp1"]),
                 "rr_blended": _r(row["rr_blended"]), "stop_distance_atr": _r(row["sl_atr"])},
        "candles_note": "[open, high, low, close, volume_relative_to_window_mean], oldest first",
        "candles_5m_last36": _candles(f, ts, 5, 36, ref),
        "candles_1h_last24": _candles(f, ts, 60, 24, ref),
        "candles_4h_last20": _candles(f, ts, 240, 20, ref),
        "indicators_5m": {"rsi14": _r(row["rsi14"], 1), "trigger_volume_rel": _r(row["vol_rel"]),
                          "dist_from_vwap_atr": _r(row["dist_vwap_atr"]), "atr_pct_of_price": _r(row["atr_pct"], 3)},
        "higher_timeframes": {"trend_4h": row["trend_4h"], "trend_1h": row["trend_1h"],
                              "structure_1h": row["structure_1h"]},
        "market_btc": {
            "btc_change_pct": {w: _r(row[f"mkt_ret_{w}"]) for w in ("1h", "4h", "24h", "session")},
            "coin_change_pct": {w: _r(row[f"tok_ret_{w}"]) for w in ("1h", "4h", "24h", "session")},
            "coin_minus_btc_pct": {w: _r(row[f"tok_ret_{w}"] - row[f"mkt_ret_{w}"])
                                   for w in ("1h", "4h", "24h", "session")},
            "btc_4h_trend": {1: "up", -1: "down", 0: "flat"}.get(int(row["mkt_trend4h"]))
            if pd.notna(row["mkt_trend4h"]) else "unknown",
            "note": "for trades on BTC itself, the market reference is ETH",
        },
        "regime": {"coin_volatility_percentile_30d": _r(row["tok_atr_pctile_30d"]),
                   "btc_volatility_percentile_30d": _r(row["mkt_atr_pctile_30d"]),
                   "coin_volume_vs_30d_avg": _r(row["tok_vol_regime"])},
        "time": {"utc_hour": int(row["hour_utc"]), "local_hour_sydney": int(row["hour_local"]),
                 "weekday": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][int(row["weekday"])],
                 "session": row["session"], "liquidity_flag": row["liquidity"]
                 if pd.notna(row["liquidity"]) else None},
    }


def submit(path, n, split, seed):
    load_dotenv()
    df = pd.read_csv(path)
    df = df[pd.to_datetime(df["ts"], utc=True) >= split]
    df = df.sample(n=min(n, len(df)), random_state=seed).reset_index(drop=True)
    df = add_market_features(df)
    frames = {s: load_frame(s) for s in df["symbol"].unique()}
    df["custom_id"] = [f"t{i:05d}" for i in range(len(df))]

    requests = []
    for _, row in df.iterrows():
        payload = build_payload(row, frames)
        requests.append(Request(custom_id=row["custom_id"], params=MessageCreateParamsNonStreaming(
            model=MODEL, max_tokens=4000,
            system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": "Grade this setup:\n" + json.dumps(payload)}])))

    client = anthropic.Anthropic()
    tok = client.messages.count_tokens(model=MODEL, system=SYSTEM,
                                       messages=requests[0]["params"]["messages"]).input_tokens
    print(f"{len(requests)} requests, ~{tok} input tokens each "
          f"(~${len(requests) * tok * 0.10 / 1e6 * 0.5:.2f} input at batch price)")
    batch = client.messages.batches.create(requests=requests)
    base = os.path.splitext(path)[0]
    df.drop(columns=["ts_dt"]).to_csv(f"{base}_ai_sample.csv", index=False)
    with open(f"{base}_ai_batch.txt", "w") as fh:
        fh.write(batch.id)
    print(f"batch {batch.id} submitted; sample -> {base}_ai_sample.csv")


def _stat(x):
    x = np.asarray(x, dtype=float)
    if len(x) < 3:
        return f"n={len(x):>4}"
    t = x.mean() / (x.std(ddof=1) / np.sqrt(len(x))) if x.std() > 0 else 0
    return f"n={len(x):>4}  avg net {x.mean():+.3f}R  win {100 * (x > 0).mean():4.1f}%  t={t:+.2f}"


def collect(path, batch_id):
    load_dotenv()
    client = anthropic.Anthropic()
    while True:
        b = client.messages.batches.retrieve(batch_id)
        if b.processing_status == "ended":
            break
        print(f"  {b.processing_status}: {b.request_counts.processing} processing", flush=True)
        time.sleep(60)
    print(f"ended: {b.request_counts.succeeded} ok, {b.request_counts.errored} errored, "
          f"{b.request_counts.expired} expired")

    grades, usage = {}, {"in": 0, "out": 0, "cache_read": 0}
    for res in client.messages.batches.results(batch_id):
        if res.result.type != "succeeded":
            continue
        msg = res.result.message
        usage["in"] += msg.usage.input_tokens
        usage["out"] += msg.usage.output_tokens
        usage["cache_read"] += msg.usage.cache_read_input_tokens or 0
        if msg.stop_reason != "end_turn":
            continue
        text = next((blk.text for blk in msg.content if blk.type == "text"), None)
        try:
            grades[res.custom_id] = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            continue
    cost = (usage["in"] * 0.10 + usage["cache_read"] * 0.01 + usage["out"] * 0.50) / 1e6 * 0.5
    print(f"tokens in {usage['in']:,} (+{usage['cache_read']:,} cached), out {usage['out']:,} "
          f"-> ~${cost:.2f} at batch prices")

    base = os.path.splitext(path)[0]
    df = pd.read_csv(f"{base}_ai_sample.csv")
    df["grade"] = df["custom_id"].map(lambda c: grades.get(c, {}).get("grade"))
    df["take"] = df["custom_id"].map(lambda c: grades.get(c, {}).get("take"))
    df["confidence"] = df["custom_id"].map(lambda c: grades.get(c, {}).get("confidence"))
    df["summary"] = df["custom_id"].map(lambda c: grades.get(c, {}).get("one_line_summary"))
    df.to_csv(f"{base}_ai_graded.csv", index=False)
    g = df[df["grade"].notna()]

    print(f"\n=== AI grades vs real outcome ({len(g)} graded test-year setups, cost {TARGET}) ===")
    print(f"  ALL setups            {_stat(g[TARGET])}")
    for grade in ("A", "B", "C"):
        print(f"  grade {grade}               {_stat(g[g['grade'] == grade][TARGET])}")
    print(f"  take=True             {_stat(g[g['take'] == True][TARGET])}")
    print(f"  take=False            {_stat(g[g['take'] == False][TARGET])}")
    sized = np.where(g["grade"] == "A", 1.0, np.where(g["grade"] == "B", 0.5, 0.0))
    traded = sized > 0
    print(f"\n  spec sizing (A=1, B=0.5, C=skip): {traded.sum()} trades, "
          f"total {np.sum(sized * g[TARGET]):+.1f}R vs take-all {g[TARGET].sum():+.1f}R")
    # chance check: how often does a random subset of the same size do as well?
    rng = np.random.default_rng(0)
    k = int(traded.sum())
    if 0 < k < len(g):
        obs = g[TARGET].values[traded].mean()
        sims = np.array([rng.choice(g[TARGET].values, k, replace=False).mean() for _ in range(5000)])
        print(f"  A+B subset avg {obs:+.3f}R; random subsets of {k} beat it {100 * (sims >= obs).mean():.1f}% of the time")
    print("\n  by grade x setup:")
    print(g.pivot_table(index="setup_type", columns="grade", values=TARGET,
                        aggfunc=["mean", "count"]).round(3).to_string())


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit")
    s.add_argument("trades")
    s.add_argument("--n", type=int, default=1000)
    s.add_argument("--split", default="2026-01-01")
    s.add_argument("--seed", type=int, default=11)
    c = sub.add_parser("collect")
    c.add_argument("trades")
    c.add_argument("batch_id")
    a = ap.parse_args()
    if a.cmd == "submit":
        submit(a.trades, a.n, pd.Timestamp(a.split, tz="UTC"), a.seed)
    else:
        collect(a.trades, a.batch_id)


if __name__ == "__main__":
    main()
