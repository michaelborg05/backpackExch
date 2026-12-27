# 5m Trading Assistant: Strategy & Implementation Spec

> Purpose: give Claude Code (and future me) the full playbook developed in a week of
> live, manual 5m trading on Bullet (SOL-PERP, ZEC-PERP), so it can be built into the
> existing trading app as an **automated 5m setup profile** with AI grading.
> The bot places and manages the trades. Rollout: backtest → paper (no real orders)
> → live. There is no "alert me, I place it" mode.
>
> **Status (2026-12-27): build stopped after §14 step 2, no edge found.**
> The engine (`intraday/`) was replayed over 2 years of 5m Binance data on SOL, ZEC, BTC and ETH:
> 5,974 trades, gross ≈ 0R (PF 0.99), net −0.09R/trade even at Bullet $1k cost. Requiring the
> candle pattern did worse than accepting any candle, and random entry times with the same
> stops/targets did as well. Every symbol and half-year was negative.
> Filters trained on 2025 and tested on 2026 (chart + BTC/market + time + volatility features)
> found no profitable subset. Neither did an AI grader (Haiku 5.5, 1,000 anonymised setups):
> its 50 "take" picks averaged −0.10R, the same as random.
> The 8 out-of-sample symbols were never run, so they remain clean for a future idea.
> Reproduce with `backtesting/intraday_replay.py`, `intraday_filter_model.py` and `intraday_ai_grader.py`.
>
> Put this file at `docs/trading-assistant-spec.md` and reference it from `CLAUDE.md`
> ("Read docs/trading-assistant-spec.md before working on the 5m assistant").

---

## 1. Design principle: hybrid, not AI-only

| Layer | Who does it | Why |
|---|---|---|
| Data, indicators, levels | **Deterministic code** | Must be exact, fast, backtestable |
| Candle patterns, setup state machines (retest / fail / confirm / invalidate) | **Deterministic code** | Binary rules decided at the candle close. No ambiguity, no latency |
| R:R gate, sizing, risk limits, time filters | **Deterministic code (hard gates)** | The AI must never be able to override these |
| Context grading (A / B / C), conflict detection, plain-English summary | **LLM (Claude API), JSON output** | Judgment across many soft factors; called only when a candidate setup exists |
| Execution and trade management | **Deterministic code** (existing order + position pipeline) | Bracket placed at entry from the per-trade exit plan (§6a); the AI grade can only veto or downsize |

Why not AI-only: an LLM looking at candles has no edge the rules don't have, isn't
deterministic, can't be backtested cleanly, and is slow and expensive per bar. The LLM
adds value as a **filter and explainer** on candidates the rules have already found.

Run the LLM in **shadow mode** first. Log its grade on every candidate, then compare the
expectancy of "all candidates" with "AI A/B-graded only". Keep it only if it adds edge.

---

## 2. Data

- **Signal data:** 5m candles from a deep venue (Binance spot/perp) where price is
  actually discovered. Bullet trades about 1% of Binance's volume and tracks the oracle.
- **Execution prices:** Bullet order book / mark price. Stops and TPs must be set from
  **Bullet** prices. The venues can differ by $0.5–1 on ZEC.
- **Higher timeframes:** 15m, 1h, 4h for context and big levels.
- **Indicators (5m):**
  - EMA20 (primary dynamic level), EMA50 (secondary)
  - Session VWAP, **reset 00:00 UTC (11:00 AEDT)**. Flag `vwap_unreliable=True` for the
    first 45 min after reset. Never use it as a stop or zone basis during that window.
  - ATR14 (stop buffers, zone widths, range-width checks)
  - Volume SMA20 (relative volume = vol / sma)
  - RSI14 (context only, not a trigger)
- **Funding:** Bullet settles hourly. Flag ±2 min around settlement (no new entries).

---

## 3. Level detection

Compute on each 5m close and keep a ranked level list per symbol:

1. **Swing highs/lows:** fractal with n=3 on 5m (and n=2 on 1h/4h for big levels).
2. **Ranges:** the last N bars (default 24 = 2h) with high–low ≤ k·ATR (default k=4).
   Store `range_high`, `range_low`, `range_width_atr`.
3. **Session/overnight levels:** prior session high/low, today's high/low, spike wicks
   with volume > 2× SMA.
4. **Round numbers:** e.g. 60.00 SOL, 600/700/800 ZEC (strong on thin venues).
5. **Double bottoms/tops:** two swing points within 0.3·ATR of each other.

**Zones** = level ± 0.15·ATR (configurable).

**Zone expiry/refresh:** recompute zones when structure changes (a new swing high/low,
or the EMA moves more than 0.5·ATR). A zone 10+ points from price after a new lower high
is stale. Replace it, don't keep waiting on it. *(Lesson: the ZEC 607–610 zone went
stale after price moved on.)*

**Role reversal:** a broken resistance becomes support and vice versa. Track
`broken_at` and `retest_count`.

---

## 4. Candle pattern definitions (exact)

Let `body = |close-open|`, `range = high-low`, `upper = high-max(open,close)`,
`lower = min(open,close)-low`.

| Pattern | Rule |
|---|---|
| **Hammer (bullish rejection)** | `lower ≥ body` AND `lower ≥ 0.5·range` AND close in top 40% of range |
| **Shooting star (bearish rejection)** | `upper ≥ body` AND `upper ≥ 0.5·range` AND close in bottom 40% |
| **Bullish engulfing** | green, `close ≥ prev.open` (prev red), body ≥ prev body |
| **Bearish engulfing** | mirror |
| **Strong close** | body ≥ 0.6·range in the trade direction |
| **Not a signal** | small body with no wick into the zone; a large body *against* the trade with a lower wick shorter than the body *(e.g. the big red ZEC candle with a short wick)* |

All patterns are evaluated **on candle close only**. A candle that looks like a hammer at
minute 4 and fades in the last seconds is not a hammer. *(Lesson: the ZEC hammer at 806.1
faded to 805.x.)*

---

## 5. Setup state machines

Each setup is a small state machine per symbol/zone:
`IDLE → ARMED → TRIGGERED → (ENTERED by human) / INVALIDATED / EXPIRED`.

### 5.1 Pullback-to-zone (trend continuation)
- **Trend filter:** for longs, price above EMA20, EMA20 rising, last 2 swing lows higher.
  Mirror for shorts.
- **ARMED:** a candle wicks into the zone (EMA20 / VWAP / broken level).
- **TRIGGERED:** a pattern (hammer or engulfing) **and** a close back beyond the trigger
  (the zone edge in the trade direction).
- **INVALIDATED:** a close through the far side of the zone (e.g. long: close < zone_low −
  0.1·ATR), or a close above the last lower high (for shorts).
- **EXPIRED:** no trigger within 6 bars of arming, or price moves >1·ATR away.

### 5.2 Breakout/breakdown + retest
- **BREAK:** a close beyond the level by ≥ 0.1·ATR. **A wick alone doesn't count.**
  *(Lesson: the ZEC wick below 801 closed at 801.5. Not a break.)*
- **RETEST:** within 12 bars, price returns to the level ± zone.
- **TRIGGERED:** the retest candle rejects (shooting star / bearish engulfing for
  breakdowns) and closes back beyond the level.
- **Out-of-order case:** break wick → bounce to level fails → then a confirmed close
  beyond. Treat it as retest already done, and trigger on the confirming close.
- **INVALIDATED:** a close back inside the range beyond the retest high/low.
- If the move runs >1·ATR without a retest, **don't chase**: mark it `MISSED`.
  *(Lesson: the SOL breakout ran to target without a retest. Missing it is the cost of
  good entries.)*

### 5.3 Range edges (fade)
- Only if `range_width_atr ≥ 3`. Narrower ranges can't produce 2:1 *(SOL 0.25-wide range
  example)*.
- Long at range_low with a hammer, short at range_high with a shooting star. Stop outside
  the range. Target just short of the opposite edge.
- Never trade the middle of a range.

### 5.4 Failed breakout (trap)
- Price closes beyond a level, then within 3–6 bars closes back inside, ideally with
  strong volume on the reversal. Trade in the reversal direction on the retest of the
  level from the other side.

---

## 6. Hard quality gate (code, not AI)

Computed from the **actual trigger candle**:

- **Stop (as built, `intraday/gate.py`):** beyond the trigger candle's extreme by
  0.25·ATR, or beyond the setup's structural extreme (retest low, trap low, range edge)
  when that is farther. Minimum 0.3·ATR, reject above 2.5·ATR. The structure itself is
  protected by the **close-based invalidation exit**, never by putting the hard stop
  inside the trigger candle's wick.
- **Target:** the next opposing level minus a buffer (0.1·ATR). TPs go just *before*
  obvious levels. Support/resistance between entry and target is the target.
- **R:R (as built):** TP1 alone ≥ 1.0R **and** blended (½ at TP1, ½ at TP2) ≥ 2.0R.
  Otherwise no trade. After the fill, blended R:R is recomputed from the real fill price
  and must be ≥ 1.5.
- **Entry freshness:** if the current price has moved > 50% of the way from entry to TP
  since the trigger close, mark `STALE`.
- **Time filters:** no new entries ±2 min around funding; `vwap_unreliable` window;
  no actionable alerts after **21:30 local** (user rule); thin-liquidity flag on
  weekends and holidays (Christmas Eve/Day, Boxing Day).
- **Correlation:** SOL and ZEC move together. Only one open position across the pair.
  If one is open, suppress new alerts on the other unless it's an explicit hedge.

---

## 6a. Per-trade exit plan (replaces profile-% SL/TP for this profile)

Today SL/TP come from `profile.take_profit_pct` / `stop_loss_pct`, computed in three
places: `PositionCalculator.calculate_position_prices` (trading_builder, bullet adapter),
`BulletAdapter._build_tpsl` (exchange-side bracket) and the backtest engine. The
`signal.ai_sl_price` / `ai_tp_price` fields set in `SignalGenerator` are never read.

Design:
- `intraday/gate.py` returns an `ExitPlan` with **absolute prices**:
  `sl_price, tp1_price, tp1_fraction, tp2_price, be_trigger_price, invalidation_level,
  invalidation_side, risk_per_unit, quantity, setup_id`.
- `TradingSignal` gains `exit_plan: Optional[ExitPlan]` (and drops the dead `ai_*_price`).
- One resolver, `resolve_exit_prices(fill_price, side, profile, exit_plan)`, replaces every
  `PositionCalculator` call and feeds `_build_tpsl`. No plan → today's profile-% behaviour,
  so other profiles are unchanged.
- **Post-fill check:** prices stay absolute (structure doesn't move because we slipped).
  Recompute R:R from the real fill. If it falls below `min_rr_after_fill` (default 1.5),
  close immediately and log `SLIPPAGE_REJECT`.
- **Sizing** comes from the plan (`risk / |fill − sl|`), capped by `max_position_size` and
  remaining daily risk. It replaces `position_size_scalar` for this profile.
- `positions` gains `exit_plan JSONB` and `setup_id` (Alembic migration, uuid4 id).
  `MonitoringService` already reads `position.sl_price` / `tp_price`, so SL/TP exits work
  as soon as these are stored per trade.
- TP1 partial + BE move + TP2 use the existing `reduce_position` partial-exit path,
  triggered from `exit_plan`. The invalidation close (§9) becomes an automatic exit,
  not an alert.
- The backtest engine reads the same `ExitPlan`, so replay and live share one exit model.

---

## 7. Multi-timeframe alignment (grading input)

- **4h trend** (EMA20 slope + swing structure) and **4h levels** (e.g. SOL 60.5–61.2
  resistance; ZEC 4h downtrend while below the 4h EMA).
- **Best:** 5m setup in the direction of the 4h trend *and* BTC direction
  (e.g. ZEC 5m lower highs + 4h downtrend + BTC red → the A-grade short that worked).
- **Weak:** 5m against 4h (e.g. SOL short at 4h resistance while the 5m trend is up → B).
- **Relative strength:** prefer longs on the strongest coin and shorts on the weakest
  (compare % change vs BTC over the session).

---

## 8. Risk & sizing (config in Postgres, editable only when flat)

User's current config (decided when calm, not mid-trade):
- `risk_per_trade_pct = 3.0`, `daily_loss_limit_pct = 6.0`
- `max_trades_per_day = 2`
- `cooldown_after_loss_min = 45`
- `b_grade_size_multiplier = 0.5`
- `no_trade_after_local = "21:30"`

Sizing: `size = (equity × risk_pct × grade_multiplier) / |entry − stop|`, also capped by
`remaining_daily_risk`. Show the **dollar risk** in every alert.

Lock config edits while a position is open (the lesson: rules that change mid-trade
aren't rules).

---

## 9. Trade management (alerts while in a position)

- **Bracket mandatory:** an alert isn't "actionable" without a stop and TP. The alert
  includes all three prices.
- **Partial TP:** TP1 at the first level (half), then stop → breakeven. TP2 at the next
  level.
- **Breakeven move:** only after a 5m close beyond the first resistance or 50% progress.
  Not earlier (noise stop-outs).
- **Invalidation exit (automatic):** when the setup's invalidation condition closes
  *before* the hard stop (e.g. a close back above the broken level for a short), exit
  at market. *(Lesson: exiting there saved ~$40 on SOL and ~$11 on
  ZEC.)*
- **Overnight flatten:** at the cutoff (default 21:30 local, configurable), close any
  open position from this profile (or reduce it, if `overnight_action = reduce`).
  *(Lesson: the 02:30 flash crash from 730 to 688.)*
- **No adding** unless the original position's stop is at breakeven and there's a new
  valid signal, with total risk ≤ the limit.

---

## 10. LLM grading layer (Claude API)

**When:** only on `TRIGGERED` (and optionally `ARMED`) state transitions, plus open-position
check-ins on invalidation-risk events. Expect ~5–30 calls a day across 2 symbols.

**Authority:** the grade can only **veto** (C → no trade) or **downsize** (B →
`b_grade_size_multiplier`). It never moves SL/TP. `suggested_adjustments` is logged only.
If it's ever applied, the §6 gate must run again. Timeout or parse failure → trade on the
code grade, at B size.

**Offline evaluation:** grade every historical setup from the replay, with symbol and date
removed and prices in ATR/% units (stops the model recalling known moves). Keep the
grader only if the A/B-only expectancy beats all-candidates in the replay.

**Model:** `claude-haiku-5-5` for routine grading (the existing handler pins an older
Haiku). Optionally a larger model for a daily
summary. Note: the Claude API is billed separately from a Pro subscription.

**Input:** structured features, not screenshots:
```json
{
  "symbol": "ZEC-PERP",
  "ts_local": "2026-12-27T09:15:00+11:00",
  "setup_type": "breakdown_retest",
  "direction": "short",
  "state": "TRIGGERED",
  "trigger_candle": {"o":804.1,"h":805.6,"l":798.7,"c":799.0,"vol_rel":1.8,"pattern":"bearish_engulfing"},
  "last_24_candles": [[o,h,l,c,v], "..."],
  "levels": {"zone":[801,805],"next_support":[[790,"double_bottom"],[784,"swing"]],"resistance":[[805.1,"vwap"],[813,"range_high"]]},
  "indicators": {"ema20":802.2,"ema20_slope":"down","vwap":805.1,"vwap_unreliable":false,"atr14":3.9,"rsi14":38},
  "htf": {"4h_trend":"down","4h_ema20":812,"1h_structure":"lower_highs"},
  "market": {"btc_change_pct_session":-1.96,"sol_change_pct":-3.14,"rel_strength_vs_btc":-0.6},
  "plan": {"entry":799.0,"stop":804.5,"tp1":791.5,"tp2":784,"rr_tp1":1.36,"rr_blended":2.0},
  "flags": {"funding_window":false,"thin_liquidity":"weekend","after_cutoff":false},
  "account": {"equity":1133.65,"remaining_daily_risk":68,"open_positions":0}
}
```

**System prompt (outline):**
"You are a disciplined intraday trading reviewer. Grade the setup using only the provided
data. Rules computed by code (R:R, sizing, time filters) are final, so don't override
them. Look for conflicts: a target blocked by nearby support, momentum against the
trigger (RSI, relative volume), a higher timeframe or BTC disagreeing, a stale VWAP,
thin liquidity. Be conservative: when unsure, grade B or C. Output JSON only matching
the schema."

**Output schema:**
```json
{
  "grade": "A|B|C",
  "take": true,
  "confidence": 0.0,
  "direction": "long|short",
  "key_reasons": ["max 3 short strings"],
  "conflicts": ["e.g. '790 double-bottom 9 pts below limits TP1'"],
  "suggested_adjustments": {"tp1": 793.0, "note": "front-run wick low at 792.5"},
  "invalidation": "5m close > 801.5",
  "watch_next": "first bounce to 801-802 = better entry",
  "one_line_summary": "Breakdown+retest short aligned with 4h and BTC; TP1 capped by 790 support."
}
```

Validate the JSON (pydantic). On a parse failure or timeout, send the alert with the code
grade only. Cache identical inputs.

---

## 11. Telegram notification format

Informational: the bot has already acted (paper or live). Mode is shown on every message.
Grades are A/B/C only.

```
🤖 [PAPER] ZEC-PERP SHORT FILLED | Breakdown + retest | AI: B (code R:R 2.0)
Entry ~799.0 | SL 804.5 | TP1 791.5 (½) | TP2 784
Risk: $34 = 6.2 ZEC (3.0%) | Daily risk left: $68
Why: below EMA/VWAP, lower highs, BTC −2.0%, 4h down
Conflicts: 790 double bottom limits TP1
Invalid if: 5m close > 801.5 (auto-exit)
Flags: weekend liquidity
```
Plus position events: `INVALIDATION EXIT`, `TP1 + BE MOVED`, `OVERNIGHT FLATTEN`,
`DAILY LIMIT REACHED`, `COOLDOWN ACTIVE`, `SLIPPAGE_REJECT`.

---

## 12. Logging & evaluation

Postgres tables (suggested): `levels`, `setups` (every state transition), `alerts`,
`ai_grades` (request/response/latency/cost), `trades` (manual entries linked to alert id),
`trade_outcomes` (MAE/MFE, R multiple, rule adherence flags).

Weekly report:
- expectancy and win rate per `setup_type × grade × direction × HTF alignment`
- "AI-approved" vs "all candidates" expectancy (is the LLM worth it?)
- rule-adherence: oversize, entered before close, no TP, after cutoff, mid-trade rule change
- missed-but-valid vs skipped-and-saved

---

## 13. Lessons from live trading (encode as rules/flags)

Wins came from: a confirmed close in the zone, the bracket set at entry, and a sensible size.
Losses came from:
1. **Oversizing** (4–5× the plan) → hard size cap in the order helper and alert.
2. **Entering on the zone touch** before confirmation → triggers only on a close.
3. **No TP set** → alert isn't actionable without a TP. Remind on entry.
4. **Late-night and impulse trades** (incl. Degen) → cutoff flag, separate Degen budget,
   log them.
5. **Changing rules mid-trade** → lock config while a position is open.
6. **Chasing missed moves / resurrecting invalidated setups** → `MISSED` / `INVALIDATED`
   states are final for that zone.
7. **Trading the middle of ranges** → range-edge-only rule and min width.
8. **Holding 5m trades overnight** on a thin book → overnight warning.

---

## 14. Architecture & build plan

**One system, no parallel path.** The setup logic lives in pure modules under
`exchange_client/intraday/` (candles in → setups/plans out; no DB or exchange calls).
Both the prod pipeline and the backtest replay import them, so there is one copy of the
logic (unlike today's TrendCache / ReplayTrendCache duplication).

- New `StrategyType.INTRADAY_SETUP`. For these profiles `SignalGenerator` hands the
  check to `intraday/setups.py`, on **5m candle close only** (not the monitor loop's
  live price). All other strategy types are untouched.
- New `TradingType.PAPER`: full pipeline, simulated fill at the Bullet book
  (taker side + measured slippage), positions flagged `is_paper`, exits managed by
  `MonitoringService` exactly as live. (The existing `SHADOW` type still trades the rules
  live, so it isn't a no-orders mode.)
- Reused as-is: candle_fetcher (5m Binance), TrendCache candle history and indicators,
  BulletAdapter, positions/TP/SL/trailing/`reduce_position`, CircuitBreaker,
  trading_hours, Telegram, AISignalHandler plumbing, dashboard.
- New persistence: `intraday_setups` (every state transition; active zones reloaded at
  warmup so restarts are stateless), `levels`, `ai_grades`; `positions.exit_plan` /
  `setup_id`.
- All existing profiles are disabled (not used live for 2 months). Runs locally against
  docker Postgres.

**Order (the replay gates everything after it):**
1. `intraday/features.py`, `levels.py`, `patterns.py`, `setups.py`, with fixture tests.
2. **Replay harness** over Binance 5m (SOL, ZEC, BTC + fresh symbols), with prices frozen
   before the run. Controls: "same setup, any candle" and random entry at the same levels.
   Fill at the next bar open plus Bullet spread. **Stop here if there's no edge out of
   sample.**
3. `gate.py` + `ExitPlan` (§6a) + resolver refactor + backtest-engine support.
4. Offline LLM grading of the replay setups (§10). Keep the grader only if it adds edge.
5. `SignalGenerator` integration + `PAPER` mode + Telegram notifications.
6. Paper forward-test. Compare its trades with what the replay predicted for the same
   period.
7. Live, at minimum size.
8. Dashboard: setup board, weekly report (§12), AI vs rules.