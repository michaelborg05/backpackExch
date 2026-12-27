"""Per-bar trade management for an ExitPlan (spec §6a / §9).

Used by the replay now and, later, by the live position monitor, so both
manage a trade the same way. Conservative intrabar ordering: if a bar touches
both the stop and a target, the stop is assumed to have traded first.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from .candles import Bar
from .config import IntradayConfig
from .gate import ExitPlan, time_block


@dataclass
class OpenTrade:
    plan: ExitPlan
    fill: float
    entry_idx: int
    entry_ts: datetime
    stop: float
    open_frac: float = 1.0
    tp1_done: bool = False
    fills: list = field(default_factory=list)     # (fraction, price, reason, idx)
    mae: float = 0.0                              # worst adverse excursion, in R
    mfe: float = 0.0                              # best favourable excursion, in R

    @property
    def risk(self) -> float:
        s = 1 if self.plan.direction == "long" else -1
        return (self.fill - self.plan.sl_price) * s

    @property
    def done(self) -> bool:
        return self.open_frac <= 1e-12


def open_trade(plan: ExitPlan, fill: float, idx: int, ts: datetime) -> OpenTrade:
    return OpenTrade(plan, fill, idx, ts, plan.sl_price)


def _exit(t: OpenTrade, frac: float, price: float, reason: str, idx: int):
    frac = min(frac, t.open_frac)
    t.fills.append((frac, price, reason, idx))
    t.open_frac -= frac


def manage_bar(t: OpenTrade, bar: Bar, idx: int, cfg: IntradayConfig) -> None:
    """Advance an open trade by one CLOSED bar (the bar after entry onwards)."""
    p = t.plan
    long = p.direction == "long"
    s = 1 if long else -1
    risk = t.risk

    adverse = (bar.l if long else bar.h)
    favour = (bar.h if long else bar.l)
    t.mae = min(t.mae, (adverse - t.fill) * s / risk)
    t.mfe = max(t.mfe, (favour - t.fill) * s / risk)

    stop_reason = "BREAKEVEN" if t.tp1_done else "STOP_LOSS"
    # 1. gap through the stop at the open
    if (bar.o <= t.stop) if long else (bar.o >= t.stop):
        _exit(t, t.open_frac, bar.o, stop_reason, idx)
        return
    hits_tp1 = (bar.h >= p.tp1_price) if long else (bar.l <= p.tp1_price)
    target_first = cfg.intrabar_target_first and not t.tp1_done and hits_tp1
    # 2. stop touched intrabar (assumed before any target on the same bar, unless
    #    the optimistic replay bound is on)
    if not target_first and ((bar.l <= t.stop) if long else (bar.h >= t.stop)):
        _exit(t, t.open_frac, t.stop, stop_reason, idx)
        return
    # 3. TP1 partial, then stop to breakeven
    if not t.tp1_done and ((bar.h >= p.tp1_price) if long else (bar.l <= p.tp1_price)):
        frac = p.tp1_fraction if p.tp2_price is not None else t.open_frac
        _exit(t, frac, p.tp1_price, "TP1", idx)
        t.tp1_done = True
        t.stop = t.fill
        if t.done:
            return
    # 4. TP2
    if t.tp1_done and p.tp2_price is not None and \
            ((bar.h >= p.tp2_price) if long else (bar.l <= p.tp2_price)):
        _exit(t, t.open_frac, p.tp2_price, "TP2", idx)
        return
    # 5. setup invalidated on the close
    if (bar.c < p.invalidation_level) if long else (bar.c > p.invalidation_level):
        _exit(t, t.open_frac, bar.c, "INVALIDATION", idx)
        return
    # 6. overnight cutoff
    if cfg.flatten_at_cutoff and time_block(bar.close_ts, cfg) == "after_cutoff":
        _exit(t, t.open_frac, bar.c, "CUTOFF", idx)
        return
    # 7. max hold
    if idx - t.entry_idx >= cfg.max_hold_bars:
        _exit(t, t.open_frac, bar.c, "MAX_HOLD", idx)


def trade_result(t: OpenTrade, cost_per_side_pct: float) -> dict:
    """R multiple and % return, net of a per-side cost (fee + spread/slippage) on notional."""
    s = 1 if t.plan.direction == "long" else -1
    gross_r = sum(fr * (px - t.fill) * s for fr, px, _, _ in t.fills) / t.risk
    gross_pct = sum(fr * (px - t.fill) * s / t.fill for fr, px, _, _ in t.fills) * 100
    cost_pct = 2 * cost_per_side_pct          # entry + exit legs (partials add no extra notional)
    cost_r = cost_pct / 100 * t.fill / t.risk
    reasons = [r for _, _, r, _ in t.fills]
    return {
        "gross_r": gross_r, "net_r": gross_r - cost_r,
        "gross_pct": gross_pct, "net_pct": gross_pct - cost_pct,
        "exit_reason": "+".join(reasons), "bars_held": t.fills[-1][3] - t.entry_idx if t.fills else 0,
        "mae_r": t.mae, "mfe_r": t.mfe,
    }
