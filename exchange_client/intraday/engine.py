"""Per-symbol intraday engine: one closed 5m bar in, zero or more Candidates out.

The same object runs in the replay and (later) inside SignalGenerator. All state
is in memory; persistence of active setups is added with the live integration.
"""
from dataclasses import dataclass, field
from typing import Optional

from .candles import Bar
from .config import IntradayConfig
from .features import FeatureState, Features
from .gate import ExitPlan, build_plan, liquidity_flag, time_block
from .levels import HTFContext, LevelBook
from .setups import (FINAL_DEAD, BreakoutRetestMachine, FailedBreakoutMachine,
                     PullbackMachine, Trigger, range_fade_trigger)

ROLE_REVERSAL_BARS = 48       # a level broken within the last 4h can be a pullback zone
MAX_ACTIVE_MACHINES = 40


@dataclass
class Candidate:
    symbol: str
    trigger: Trigger
    plan: Optional[ExitPlan]
    reject: Optional[str]          # None = passes every hard gate
    context: dict = field(default_factory=dict)


class IntradayEngine:
    def __init__(self, symbol: str, cfg: IntradayConfig):
        self.symbol = symbol
        self.cfg = cfg
        self.feats = FeatureState(cfg)
        self.htf = HTFContext(cfg)
        self.book = LevelBook(cfg)
        self.machines: dict = {}
        self.dead: dict = {}            # key -> idx until which it can't re-arm
        self.idx = -1
        self.prev_bar: Optional[Bar] = None
        self.prev_f: Optional[Features] = None

    # ── helpers ─────────────────────────────────────────────────────────
    def _can_create(self, key: str, setup_type: str, direction: str, level: float, atr: float) -> bool:
        if key in self.machines or self.dead.get(key, -1) >= self.idx:
            return False
        if len(self.machines) >= MAX_ACTIVE_MACHINES:
            return False
        tol = self.cfg.level_merge_atr * atr
        return not any(m.setup_type == setup_type and m.direction == direction
                       and abs(m.level - level) < tol for m in self.machines.values())

    def _context(self, f: Features, bar: Bar, market: Optional[dict]) -> dict:
        atr = f.atr
        return {
            "rsi14": f.rsi, "vol_rel": f.vol_rel, "atr14": atr,
            "atr_pct": atr / bar.c * 100,
            "ema20_slope_atr": f.ema20_slope / atr if atr else None,
            "dist_ema20_atr": (bar.c - f.ema20) / atr, "dist_ema50_atr": (bar.c - f.ema50) / atr,
            "dist_vwap_atr": (bar.c - f.vwap) / atr if f.vwap else None,
            "vwap_unreliable": f.vwap_unreliable,
            "trend_4h": self.htf.trend(240), "trend_1h": self.htf.trend(60),
            "structure_1h": self.htf.structure(60), "structure_4h": self.htf.structure(240),
            "higher_lows_5m": self.book.higher_lows(), "lower_highs_5m": self.book.lower_highs(),
            "liquidity": liquidity_flag(bar.close_ts, self.cfg),
            "market": market or {},
        }

    def _pullback_zones(self, direction: str, f: Features) -> list:
        zones = []
        want = "up" if direction == "long" else "down"
        for lv in self.book.broken_levels(want, self.idx - ROLE_REVERSAL_BARS):
            zones.append((lv.price, f"broken_{lv.kind}"))
        if f.vwap is not None and not f.vwap_unreliable:
            zones.append((f.vwap, "vwap"))
        zones.append((f.ema20, "ema20"))
        return zones

    def _maybe_arm_pullbacks(self, bar: Bar, f: Features) -> list:
        cfg, pf, atr = self.cfg, self.prev_f, f.atr
        if pf is None or not pf.ready or self.prev_bar is None:
            return []
        zh = cfg.zone_half_width_atr * atr
        new = []
        for direction in ("long", "short"):
            if any(m.setup_type == "pullback" and m.direction == direction
                   for m in self.machines.values()):
                continue
            if direction == "long":
                trend_ok = pf.close > pf.ema20 and f.ema20_slope > 0 and self.book.higher_lows()
            else:
                trend_ok = pf.close < pf.ema20 and f.ema20_slope < 0 and self.book.lower_highs()
            if not trend_ok:
                continue
            for level, kind in self._pullback_zones(direction, f):
                if direction == "long":
                    fresh = self.prev_bar.l > level + zh          # arrived from above
                    touched = bar.l <= level + zh
                    through = bar.c < level - zh - cfg.invalidation_buffer_atr * atr
                else:
                    fresh = self.prev_bar.h < level - zh
                    touched = bar.h >= level - zh
                    through = bar.c > level + zh + cfg.invalidation_buffer_atr * atr
                if not (fresh and touched) or through:
                    continue
                key = f"pullback:{direction}:{kind}@{level / atr:.0f}"
                if not self._can_create(key, "pullback", direction, level, atr):
                    continue
                m = PullbackMachine(key, direction, level, kind, zh, self.idx, cfg)
                self.machines[key] = m
                new.append(m)
                break                                          # one zone per direction
        return new

    # ── main entry ──────────────────────────────────────────────────────
    def on_bar(self, bar: Bar, market: Optional[dict] = None) -> list:
        cfg = self.cfg
        self.idx += 1
        idx = self.idx
        f = self.feats.update(bar)
        self.htf.update(bar)
        events = self.book.update(bar, f.atr, idx, self.htf.new_levels)

        # wait for 5m indicators AND the 4h EMA (~3.5 days of history) before trading
        if not f.ready or self.htf.trend(240) == "unknown":
            self.prev_bar, self.prev_f = bar, f
            return []
        atr = f.atr
        zh = cfg.zone_half_width_atr * atr
        triggers = []

        # 1. advance existing machines on this close
        for key, m in list(self.machines.items()):
            t = m.step(bar, self.prev_bar, f, idx)
            if t:
                triggers.append(t)
            if not m.active:
                if m.state in FINAL_DEAD:
                    self.dead[key] = idx + cfg.dead_zone_bars
                del self.machines[key]

        # 2. new machines from this bar's breaks (they start stepping next bar)
        for ev in events:
            lv = ev.level
            bo_dir = "long" if ev.direction == "up" else "short"
            fb_dir = "short" if ev.direction == "up" else "long"
            if "breakout_retest" in cfg.enabled_setups:
                key = f"breakout_retest:{bo_dir}:{lv.key}"
                if self._can_create(key, "breakout_retest", bo_dir, lv.price, atr):
                    self.machines[key] = BreakoutRetestMachine(key, bo_dir, lv.price, lv.kind, zh, idx, cfg)
            if "failed_breakout" in cfg.enabled_setups:
                key = f"failed_breakout:{fb_dir}:{lv.key}"
                if self._can_create(key, "failed_breakout", fb_dir, lv.price, atr):
                    m = FailedBreakoutMachine(key, fb_dir, lv.price, lv.kind, zh, idx, cfg)
                    m.trap_extreme = bar.l if fb_dir == "long" else bar.h
                    self.machines[key] = m

        # 3. pullbacks can arm and trigger on the same bar
        if "pullback" in cfg.enabled_setups:
            for m in self._maybe_arm_pullbacks(bar, f):
                t = m.step(bar, self.prev_bar, f, idx)
                if t:
                    triggers.append(t)
                if not m.active:
                    if m.state in FINAL_DEAD:
                        self.dead[m.key] = idx + cfg.dead_zone_bars
                    del self.machines[m.key]

        # 4. range edges (single-bar)
        if "range_fade" in cfg.enabled_setups:
            t = range_fade_trigger(bar, self.prev_bar, f, idx, self.book.prev_range, cfg)
            if t:
                triggers.append(t)

        # 5. gate every trigger
        out = []
        if triggers:
            ctx = self._context(f, bar, market)
            extra = [(f.ema50, "ema50")]
            if f.vwap is not None and not f.vwap_unreliable:
                extra.append((f.vwap, "vwap"))
            blocked = time_block(bar.close_ts, cfg)
            for t in triggers:
                plan, reason = build_plan(t, f, self.book, cfg, extra)
                out.append(Candidate(self.symbol, t, plan, blocked or reason, ctx))

        self.prev_bar, self.prev_f = bar, f
        return out
