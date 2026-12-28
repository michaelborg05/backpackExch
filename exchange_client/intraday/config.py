"""All tunables for the intraday engine, in one place.

Defaults follow docs/trading_assistant_spec.md. Later this is loaded from a
profile's JSON params; for now the replay builds it directly.
"""
from dataclasses import dataclass, field, asdict


@dataclass
class IntradayConfig:
    # ── Indicators (5m) ──────────────────────────────────────────────────
    ema_fast: int = 20
    ema_slow: int = 50
    atr_period: int = 14
    rsi_period: int = 14
    vol_sma_period: int = 20
    ema_slope_lookback: int = 3          # bars for EMA20 slope sign
    vwap_unreliable_minutes: int = 45    # after the 00:00 UTC reset

    # ── Levels ───────────────────────────────────────────────────────────
    swing_n_5m: int = 3                  # fractal half-width on 5m
    swing_n_htf: int = 2                 # fractal half-width on 1h / 4h
    max_swings_kept: int = 30
    swing_max_age_bars: int = 576        # 2 days of 5m bars
    range_bars: int = 24                 # 2h
    range_max_width_atr: float = 4.0     # a "range" is high-low <= k*ATR
    zone_half_width_atr: float = 0.15
    double_tol_atr: float = 0.3
    break_close_atr: float = 0.1         # close beyond level by this to count as a break
    level_merge_atr: float = 0.15        # levels closer than this are one level
    max_level_dist_atr: float = 8.0      # ignore levels farther than this from price

    # ── Setups ───────────────────────────────────────────────────────────
    enabled_setups: tuple = ("pullback", "breakout_retest", "range_fade", "failed_breakout")
    require_pattern: bool = True         # False = "any candle" control
    pullback_expiry_bars: int = 6
    pullback_away_atr: float = 1.0
    invalidation_buffer_atr: float = 0.1
    retest_window_bars: int = 12
    missed_run_atr: float = 1.0
    range_min_width_atr: float = 3.0
    failed_break_min_bars: int = 1       # reclaim must come at least this many bars after the break
    failed_break_max_bars: int = 6
    failed_retest_window_bars: int = 6
    dead_zone_bars: int = 288            # an invalidated/missed zone can't re-arm for 1 day

    # ── Gate / plan ──────────────────────────────────────────────────────
    stop_buffer_atr: float = 0.25
    min_stop_atr: float = 0.3
    max_stop_atr: float = 2.5
    target_buffer_atr: float = 0.1
    min_target_dist_atr: float = 0.5     # a level closer than this isn't a target
    target_skip_below_rr: float = 0.0    # >0: skip levels nearer than this many R (pick R:R first, then the level)
    single_target: bool = False          # one TP for the whole position (no TP1 partial / breakeven)
    min_rr_tp1: float = 1.0
    min_rr_blended: float = 2.0
    min_rr_after_fill: float = 1.5       # blended, recomputed from the real fill
    tp1_fraction: float = 0.5
    stale_progress: float = 0.5          # fill moved > this fraction of entry->TP1: skip

    # ── Time filters ─────────────────────────────────────────────────────
    local_tz: str = "Australia/Sydney"
    no_entry_after_local: str = "21:30"
    no_entry_before_local: str = "07:00"
    block_funding_window: bool = True    # Bullet funding settles hourly
    funding_window_minutes: int = 2
    flatten_at_cutoff: bool = True
    max_hold_bars: int = 72              # 6h safety exit
    intrabar_target_first: bool = False  # replay only: optimistic bound (target before stop on one bar)

    # ── Risk (live sizing; replay reports in R) ──────────────────────────
    risk_per_trade_pct: float = 2.0
    b_grade_size_multiplier: float = 0.5

    def to_dict(self) -> dict:
        d = asdict(self)
        d["enabled_setups"] = list(self.enabled_setups)
        return d
