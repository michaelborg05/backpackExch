"""Hard quality gate (spec §6): turns a Trigger into an ExitPlan, or a reject reason.

Nothing here can be overridden by the AI grader.

Stop rule: the hard stop sits beyond the trigger candle's extreme by
stop_buffer_atr, or beyond the setup's structural extreme (retest low, trap low,
range edge) when that is farther. The setup's structure is protected by the
CLOSE-based invalidation exit, not by moving the hard stop inside the candle.
"""
from dataclasses import dataclass, asdict, field
from datetime import datetime, time
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from .config import IntradayConfig
from .features import Features
from .setups import Trigger


@dataclass
class ExitPlan:
    setup_type: str
    direction: str
    entry_ref: float               # trigger close; the real fill is re-checked
    sl_price: float
    tp1_price: float
    tp1_fraction: float
    tp2_price: Optional[float]
    be_trigger_price: float        # stop -> breakeven once this trades
    invalidation_level: float      # close beyond this = exit
    risk_per_unit: float
    rr_tp1: float
    rr_blended: float
    tp1_kind: str
    tp2_kind: Optional[str]
    atr: float
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def time_block(close_ts: datetime, cfg: IntradayConfig) -> Optional[str]:
    """Reason entries are blocked at this bar close, or None."""
    local = close_ts.astimezone(ZoneInfo(cfg.local_tz)).time()
    after, before = _hhmm(cfg.no_entry_after_local), _hhmm(cfg.no_entry_before_local)
    if after > before:          # window wraps midnight, e.g. 21:30 -> 07:00
        if local >= after or local < before:
            return "after_cutoff"
    elif after <= local < before:
        return "after_cutoff"
    if cfg.block_funding_window:
        m = close_ts.minute
        if m <= cfg.funding_window_minutes or m >= 60 - cfg.funding_window_minutes:
            return "funding_window"
    return None


def liquidity_flag(close_ts: datetime, cfg: IntradayConfig) -> Optional[str]:
    local = close_ts.astimezone(ZoneInfo(cfg.local_tz))
    if (local.month, local.day) in ((12, 24), (12, 25), (12, 26), (12, 31), (1, 1)):
        return "holiday"
    if local.weekday() >= 5:
        return "weekend"
    return None


def build_plan(trig: Trigger, f: Features, book, cfg: IntradayConfig,
               extra_levels: list = ()) -> Tuple[Optional[ExitPlan], Optional[str]]:
    atr = f.atr
    long = trig.direction == "long"
    s = 1 if long else -1
    entry = trig.bar.c
    buf = cfg.stop_buffer_atr * atr
    notes = []

    # ── stop ────────────────────────────────────────────────────────────
    stop = trig.bar.l - buf if long else trig.bar.h + buf
    if trig.stop_anchor is not None:
        anchored = trig.stop_anchor - buf if long else trig.stop_anchor + buf
        if (anchored < stop) if long else (anchored > stop):
            stop = anchored
            notes.append("stop_at_structure")
    dist = (entry - stop) * s
    if dist < cfg.min_stop_atr * atr:
        stop = entry - s * cfg.min_stop_atr * atr
        dist = cfg.min_stop_atr * atr
        notes.append("stop_widened_to_min")
    if dist > cfg.max_stop_atr * atr:
        return None, "stop_too_wide"

    # ── targets: the next opposing levels, front-run by target_buffer ───
    min_d = cfg.min_target_dist_atr * atr
    extra = list(extra_levels)
    if trig.target_override is not None:
        extra.append((trig.target_override, "range_edge"))
    if long:
        lv = book.resistances_above(entry, atr, extra)
    else:
        lv = book.supports_below(entry, atr, extra)
    lv = [(p, k) for p, k in lv if (p - entry) * s >= min_d + cfg.target_buffer_atr * atr]
    if trig.target_override is not None:      # range fade: nothing beyond the opposite edge
        lv = [(p, k) for p, k in lv if (p - trig.target_override) * s <= 1e-12]
    tbuf = cfg.target_buffer_atr * atr
    if cfg.target_skip_below_rr > 0:          # choose the R:R first, then the first level that delivers it
        lv = [(p, k) for p, k in lv if (p - s * tbuf - entry) * s / dist >= cfg.target_skip_below_rr]
    if not lv:
        return None, "no_target"
    tp1_p, tp1_k = lv[0]
    tp1 = tp1_p - s * tbuf
    tp2 = tp2_k = None
    if not cfg.single_target:
        for p, k in lv[1:]:
            if (p - tp1_p) * s >= min_d:
                tp2, tp2_k = p - s * tbuf, k
                break

    rr1 = (tp1 - entry) * s / dist
    if tp2 is not None:
        rr2 = (tp2 - entry) * s / dist
        blended = cfg.tp1_fraction * rr1 + (1 - cfg.tp1_fraction) * rr2
    else:
        blended = rr1
    plan = ExitPlan(trig.setup_type, trig.direction, entry, stop, tp1,
                    cfg.tp1_fraction if tp2 is not None else 1.0, tp2, tp1,
                    trig.invalidation_level, dist, rr1, blended, tp1_k, tp2_k, atr, notes)
    if rr1 < cfg.min_rr_tp1:
        return plan, "rr_tp1"
    if blended < cfg.min_rr_blended:
        return plan, "rr_blended"
    return plan, None


def recheck_after_fill(plan: ExitPlan, fill: float, cfg: IntradayConfig) -> Tuple[bool, str, float]:
    """Prices stay absolute; re-score from the real fill. Returns (ok, reason, rr_blended)."""
    s = 1 if plan.direction == "long" else -1
    risk = (fill - plan.sl_price) * s
    if risk <= 0:
        return False, "fill_beyond_stop", 0.0
    progress = (fill - plan.entry_ref) * s / ((plan.tp1_price - plan.entry_ref) * s)
    if progress > cfg.stale_progress:
        return False, "stale", 0.0
    rr1 = (plan.tp1_price - fill) * s / risk
    if plan.tp2_price is not None:
        rr2 = (plan.tp2_price - fill) * s / risk
        blended = plan.tp1_fraction * rr1 + (1 - plan.tp1_fraction) * rr2
    else:
        blended = rr1
    if rr1 <= 0:
        return False, "fill_beyond_tp1", blended
    if blended < cfg.min_rr_after_fill:
        return False, "slippage_reject", blended
    return True, "", blended
