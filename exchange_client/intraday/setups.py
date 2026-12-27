"""Setup state machines (spec §5).

Each machine lives per (setup_type, direction, level/zone) and moves through
    ARMED / BROKEN / RETESTING / RECLAIMED  ->  TRIGGERED | INVALIDATED | EXPIRED | MISSED
on closed 5m bars only. INVALIDATED and MISSED are final for that zone: the
engine keeps the key dead for `dead_zone_bars` so it can't be resurrected.
"""
from dataclasses import dataclass, field
from typing import Optional

from .candles import Bar
from .config import IntradayConfig
from .features import Features
from .patterns import rejection_pattern

TERMINAL = ("TRIGGERED", "INVALIDATED", "EXPIRED", "MISSED")
FINAL_DEAD = ("INVALIDATED", "MISSED")


@dataclass
class Trigger:
    setup_type: str
    direction: str                 # 'long' | 'short'
    idx: int                       # bar index of the trigger close
    bar: Bar
    pattern: str
    level: float                   # the level / zone centre the setup is built on
    level_kind: str
    zone_lo: float
    zone_hi: float
    invalidation_level: float      # a CLOSE beyond this ends the trade early
    stop_anchor: Optional[float]   # extreme the hard stop must sit beyond (None = trigger candle)
    target_override: Optional[float] = None   # range fade: the opposite edge
    armed_idx: int = 0
    meta: dict = field(default_factory=dict)


def _sign(direction: str) -> int:
    return 1 if direction == "long" else -1


def _confirm(bar: Bar, prev: Optional[Bar], direction: str, cfg: IntradayConfig) -> Optional[str]:
    """Pattern that confirms the setup. With require_pattern=False (the 'any candle'
    control) any close in the trade direction's favour counts."""
    p = rejection_pattern(bar, prev, direction)
    if p:
        return p
    if not cfg.require_pattern:
        return "any_candle"
    return None


class Machine:
    setup_type = "base"

    def __init__(self, key: str, direction: str, level: float, level_kind: str,
                 zone_half: float, idx: int, cfg: IntradayConfig):
        self.key = key
        self.direction = direction
        self.level = level
        self.level_kind = level_kind
        self.zone_lo = level - zone_half
        self.zone_hi = level + zone_half
        self.zone_half = zone_half
        self.created_idx = idx
        self.cfg = cfg
        self.state = "ARMED"
        self.ended_idx: Optional[int] = None

    @property
    def active(self) -> bool:
        return self.state not in TERMINAL

    def _end(self, state: str, idx: int):
        self.state = state
        self.ended_idx = idx

    # near edge = the zone edge the trade comes FROM (long: zone_hi), far edge = the other side
    def _near(self):
        return self.zone_hi if self.direction == "long" else self.zone_lo

    def _far(self):
        return self.zone_lo if self.direction == "long" else self.zone_hi

    def _closed_through_far(self, bar: Bar, atr: float) -> bool:
        buf = self.cfg.invalidation_buffer_atr * atr
        return (bar.c < self._far() - buf) if self.direction == "long" else (bar.c > self._far() + buf)

    def _closed_beyond_near(self, bar: Bar) -> bool:
        return bar.c > self._near() if self.direction == "long" else bar.c < self._near()

    def _touched(self, bar: Bar, slack: float = 0.0) -> bool:
        """Did the bar's wick reach the zone from the trade side?"""
        return (bar.l <= self._near() + slack) if self.direction == "long" \
            else (bar.h >= self._near() - slack)

    def invalidation_level(self, atr: float) -> float:
        buf = self.cfg.invalidation_buffer_atr * atr
        return self._far() - buf if self.direction == "long" else self._far() + buf

    def step(self, bar: Bar, prev: Optional[Bar], f: Features, idx: int) -> Optional[Trigger]:
        raise NotImplementedError


class PullbackMachine(Machine):
    """5.1 Trend continuation: wick into EMA20 / VWAP / broken level, then a confirming close."""
    setup_type = "pullback"

    def step(self, bar, prev, f, idx):
        cfg, atr = self.cfg, f.atr
        if self._closed_through_far(bar, atr):
            self._end("INVALIDATED", idx)
            return None
        pat = _confirm(bar, prev, self.direction, cfg)
        if pat and self._closed_beyond_near(bar) and self._touched(bar, slack=self.zone_half):
            self._end("TRIGGERED", idx)
            return Trigger(self.setup_type, self.direction, idx, bar, pat, self.level,
                           self.level_kind, self.zone_lo, self.zone_hi,
                           self.invalidation_level(atr), stop_anchor=None,
                           armed_idx=self.created_idx)
        away = (bar.c - self._near()) * _sign(self.direction)
        if idx - self.created_idx >= cfg.pullback_expiry_bars or away > cfg.pullback_away_atr * atr:
            self._end("EXPIRED", idx)
        return None


class BreakoutRetestMachine(Machine):
    """5.2 Close beyond a level, retest within N bars, rejection close back beyond it."""
    setup_type = "breakout_retest"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.state = "BROKEN"
        self.retest_extreme: Optional[float] = None

    def step(self, bar, prev, f, idx):
        cfg, atr = self.cfg, f.atr
        s = _sign(self.direction)
        if idx - self.created_idx > cfg.retest_window_bars:
            self._end("EXPIRED", idx)
            return None
        if self.state == "BROKEN":
            if self._touched(bar):
                self.state = "RETESTING"
            elif (bar.h - self.level if s > 0 else self.level - bar.l) > cfg.missed_run_atr * atr:
                self._end("MISSED", idx)          # ran without a retest: don't chase
                return None
            else:
                return None
        # RETESTING
        ext = bar.l if s > 0 else bar.h
        self.retest_extreme = ext if self.retest_extreme is None else \
            (min(self.retest_extreme, ext) if s > 0 else max(self.retest_extreme, ext))
        if self._closed_through_far(bar, atr):
            self._end("INVALIDATED", idx)
            return None
        pat = _confirm(bar, prev, self.direction, cfg)
        beyond_level = bar.c > self.level if s > 0 else bar.c < self.level
        if pat and beyond_level and self._touched(bar, slack=self.zone_half):
            self._end("TRIGGERED", idx)
            return Trigger(self.setup_type, self.direction, idx, bar, pat, self.level,
                           self.level_kind, self.zone_lo, self.zone_hi,
                           self.invalidation_level(atr), stop_anchor=self.retest_extreme,
                           armed_idx=self.created_idx)
        return None


class FailedBreakoutMachine(Machine):
    """5.4 Trap: close beyond a level, close back inside within a few bars, then a
    rejection on the retest from the other side. `direction` is the REVERSAL side."""
    setup_type = "failed_breakout"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.state = "BROKEN"
        self.trap_extreme: Optional[float] = None
        self.reclaim_idx: Optional[int] = None
        self.reclaim_vol_rel: Optional[float] = None

    def step(self, bar, prev, f, idx):
        cfg, atr = self.cfg, f.atr
        s = _sign(self.direction)
        ext = bar.l if s > 0 else bar.h
        if self.state == "BROKEN":
            self.trap_extreme = ext if self.trap_extreme is None else \
                (min(self.trap_extreme, ext) if s > 0 else max(self.trap_extreme, ext))
            age = idx - self.created_idx
            if age > cfg.failed_break_max_bars:
                self._end("EXPIRED", idx)
                return None
            back_inside = bar.c > self.level if s > 0 else bar.c < self.level
            if back_inside and age >= cfg.failed_break_min_bars:
                self.state = "RECLAIMED"
                self.reclaim_idx = idx
                self.reclaim_vol_rel = f.vol_rel
            return None
        # RECLAIMED: wait for a retest from the other side
        if idx - self.reclaim_idx > cfg.failed_retest_window_bars:
            self._end("EXPIRED", idx)
            return None
        if self._closed_through_far(bar, atr):
            self._end("INVALIDATED", idx)
            return None
        pat = _confirm(bar, prev, self.direction, cfg)
        beyond_level = bar.c > self.level if s > 0 else bar.c < self.level
        if pat and beyond_level and self._touched(bar, slack=self.zone_half):
            self._end("TRIGGERED", idx)
            return Trigger(self.setup_type, self.direction, idx, bar, pat, self.level,
                           self.level_kind, self.zone_lo, self.zone_hi,
                           self.invalidation_level(atr), stop_anchor=self.trap_extreme,
                           armed_idx=self.created_idx,
                           meta={"reclaim_vol_rel": self.reclaim_vol_rel})
        return None


def range_fade_trigger(bar: Bar, prev: Optional[Bar], f: Features, idx: int, rng,
                       cfg: IntradayConfig) -> Optional[Trigger]:
    """5.3 Single-bar setup at a range edge. `rng` is the range as it stood BEFORE this bar."""
    if rng is None or not (cfg.range_min_width_atr <= rng.width_atr <= cfg.range_max_width_atr):
        return None
    atr = f.atr
    zh = cfg.zone_half_width_atr * atr
    width = rng.high - rng.low
    inv_buf = cfg.invalidation_buffer_atr * atr
    for direction in ("long", "short"):
        if direction == "long":
            edge, opp = rng.low, rng.high
            touched = bar.l <= edge + zh
            inside = edge < bar.c <= edge + width / 3.0      # never the middle of the range
            anchor = min(bar.l, edge)
            inv = edge - zh - inv_buf
        else:
            edge, opp = rng.high, rng.low
            touched = bar.h >= edge - zh
            inside = edge - width / 3.0 <= bar.c < edge
            anchor = max(bar.h, edge)
            inv = edge + zh + inv_buf
        if not (touched and inside):
            continue
        pat = _confirm(bar, prev, direction, cfg)
        if not pat:
            continue
        return Trigger("range_fade", direction, idx, bar, pat, edge,
                       "range_low" if direction == "long" else "range_high",
                       edge - zh, edge + zh, inv, stop_anchor=anchor,
                       target_override=opp, armed_idx=idx,
                       meta={"range_width_atr": rng.width_atr})
    return None
