"""Level detection (spec §3): swings, ranges, prior/today session H/L, round numbers,
double tops/bottoms, role reversal, and higher-timeframe context.

No lookahead: a fractal swing at bar i is only CONFIRMED (and visible) once the
n bars to its right have closed.
"""
import math
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from .candles import Bar, Resampler
from .config import IntradayConfig
from .features import EMA


# Kinds that act as resistance when above price and support when below.
# Every level can play both roles; `kind` is kept for grading and reporting.
@dataclass
class Level:
    price: float
    kind: str                       # swing_high, swing_low, swing_high_1h, pdh, round, double_top, ...
    created_idx: int
    broken_dir: Optional[str] = None   # 'up' (closed above) / 'down' (closed below)
    broken_idx: Optional[int] = None
    retest_count: int = 0

    @property
    def key(self) -> str:
        return f"{self.kind}@{self.price:.8g}"


@dataclass
class BreakEvent:
    level: Level
    direction: str                  # 'up' = closed above, 'down' = closed below


@dataclass
class RangeInfo:
    high: float
    low: float
    width_atr: float


class SwingTracker:
    """Fractal swings with half-width n. Returns swings as they are confirmed."""

    def __init__(self, n: int):
        self.n = n
        self.win: deque = deque(maxlen=2 * n + 1)

    def update(self, bar: Bar, idx: int):
        self.win.append((idx, bar))
        if len(self.win) < self.win.maxlen:
            return None, None
        c_idx, c = self.win[self.n]
        left = [b for _, b in list(self.win)[: self.n]]
        right = [b for _, b in list(self.win)[self.n + 1:]]
        hi = lo = None
        if c.h > max(b.h for b in left) and c.h >= max(b.h for b in right):
            hi = (c.h, c_idx, c.ts)
        if c.l < min(b.l for b in left) and c.l <= min(b.l for b in right):
            lo = (c.l, c_idx, c.ts)
        return hi, lo


def round_step(price: float) -> float:
    """Psychological step for a price: 60 -> 10, 700 -> 100, 95000 -> 10000.
    Half-steps are also returned by round_levels_near()."""
    if price <= 0:
        return 1.0
    return 10 ** math.floor(math.log10(price))


def round_levels_near(price: float, dist: float) -> list:
    step = round_step(price) / 2.0
    lo = math.floor((price - dist) / step) * step
    out = []
    p = lo
    while p <= price + dist:
        if p > 0:
            out.append(round(p, 10))
        p += step
    return out


class HTFContext:
    """1h and 4h bars resampled from the 5m stream: EMA20 trend + swing structure."""

    def __init__(self, cfg: IntradayConfig):
        self.cfg = cfg
        self.tfs = {}
        for tf in (60, 240):
            self.tfs[tf] = {
                "rs": Resampler(tf), "ema": EMA(20), "ema_prev": None,
                "swings": SwingTracker(cfg.swing_n_htf), "idx": 0,
                "highs": deque(maxlen=3), "lows": deque(maxlen=3), "last_close": None,
            }
        self.new_levels: list = []

    def update(self, bar: Bar):
        self.new_levels = []
        for tf, st in self.tfs.items():
            for hb in st["rs"].update(bar):
                st["ema_prev"] = st["ema"].value
                st["ema"].update(hb.c)
                st["last_close"] = hb.c
                hi, lo = st["swings"].update(hb, st["idx"])
                st["idx"] += 1
                tag = "1h" if tf == 60 else "4h"
                if hi:
                    st["highs"].append(hi[0])
                    self.new_levels.append((hi[0], f"swing_high_{tag}"))
                if lo:
                    st["lows"].append(lo[0])
                    self.new_levels.append((lo[0], f"swing_low_{tag}"))

    def trend(self, tf: int) -> str:
        st = self.tfs[tf]
        e, p, c = st["ema"].value, st["ema_prev"], st["last_close"]
        if e is None or p is None or c is None:
            return "unknown"
        if c > e and e > p:
            return "up"
        if c < e and e < p:
            return "down"
        return "flat"

    def ema20(self, tf: int) -> Optional[float]:
        return self.tfs[tf]["ema"].value

    def structure(self, tf: int) -> str:
        st = self.tfs[tf]
        h, l = list(st["highs"]), list(st["lows"])
        if len(h) < 2 or len(l) < 2:
            return "unknown"
        hh, hl = h[-1] > h[-2], l[-1] > l[-2]
        if hh and hl:
            return "up"            # higher highs and higher lows
        if not hh and not hl:
            return "down"          # lower highs and lower lows
        return "contracting" if hl else "expanding"


class LevelBook:
    def __init__(self, cfg: IntradayConfig):
        self.cfg = cfg
        self.swings = SwingTracker(cfg.swing_n_5m)
        self.levels: list = []                    # static levels (swings, pdh/pdl, round, doubles, htf)
        self.bars: deque = deque(maxlen=cfg.range_bars)
        self.swing_highs: deque = deque(maxlen=6)  # recent 5m swing prices for structure
        self.swing_lows: deque = deque(maxlen=6)
        self.day = None
        self.today_h: Optional[float] = None
        self.today_l: Optional[float] = None
        self.pdh: Optional[float] = None
        self.pdl: Optional[float] = None
        self.prev_range: Optional[RangeInfo] = None
        self.range: Optional[RangeInfo] = None
        self.prev_close: Optional[float] = None

    # ── maintenance ─────────────────────────────────────────────────────
    def _add(self, price: float, kind: str, idx: int):
        for lv in self.levels:
            if lv.kind == kind and abs(lv.price - price) < 1e-12:
                return lv
        lv = Level(price, kind, idx)
        self.levels.append(lv)
        return lv

    def update(self, bar: Bar, atr: Optional[float], idx: int, htf_new: list) -> list:
        """Ingest one closed bar. Returns BreakEvents (closes beyond a level) for this bar."""
        cfg = self.cfg

        # session levels (UTC day)
        d = bar.ts.date()
        if d != self.day:
            if self.day is not None:
                self.pdh, self.pdl = self.today_h, self.today_l
                self.levels = [lv for lv in self.levels if lv.kind not in ("pdh", "pdl")]
                self._add(self.pdh, "pdh", idx)
                self._add(self.pdl, "pdl", idx)
            self.day = d
            self.today_h, self.today_l = bar.h, bar.l
        else:
            self.today_h = max(self.today_h, bar.h)
            self.today_l = min(self.today_l, bar.l)

        # 5m swings + double tops/bottoms
        hi, lo = self.swings.update(bar, idx)
        if hi:
            if atr and any(abs(hi[0] - p) <= cfg.double_tol_atr * atr for p in self.swing_highs):
                self._add(max([hi[0]] + [p for p in self.swing_highs
                                         if abs(hi[0] - p) <= cfg.double_tol_atr * atr]),
                          "double_top", idx)
            self.swing_highs.append(hi[0])
            self._add(hi[0], "swing_high", hi[1])
        if lo:
            if atr and any(abs(lo[0] - p) <= cfg.double_tol_atr * atr for p in self.swing_lows):
                self._add(min([lo[0]] + [p for p in self.swing_lows
                                         if abs(lo[0] - p) <= cfg.double_tol_atr * atr]),
                          "double_bottom", idx)
            self.swing_lows.append(lo[0])
            self._add(lo[0], "swing_low", lo[1])

        for price, kind in htf_new:
            self._add(price, kind, idx)

        # round numbers near price
        if atr:
            for p in round_levels_near(bar.c, cfg.max_level_dist_atr * atr):
                self._add(p, "round", idx)

        # prune: old 5m swings, far-away levels
        keep = []
        for lv in self.levels:
            if lv.kind in ("swing_high", "swing_low", "double_top", "double_bottom") \
                    and idx - lv.created_idx > cfg.swing_max_age_bars:
                continue
            if atr and abs(lv.price - bar.c) > 3 * cfg.max_level_dist_atr * atr:
                continue
            keep.append(lv)
        self.levels = keep

        # breaks: a CLOSE beyond the level by break_close_atr (a wick alone doesn't count)
        events = []
        if atr:
            buf = cfg.break_close_atr * atr
            for lv in self.levels:
                if lv.created_idx >= idx:      # can't break on the bar that created it
                    continue
                if bar.c > lv.price + buf and lv.broken_dir != "up" and \
                        (self.prev_close is None or self.prev_close <= lv.price + buf):
                    lv.broken_dir, lv.broken_idx = "up", idx
                    events.append(BreakEvent(lv, "up"))
                elif bar.c < lv.price - buf and lv.broken_dir != "down" and \
                        (self.prev_close is None or self.prev_close >= lv.price - buf):
                    lv.broken_dir, lv.broken_idx = "down", idx
                    events.append(BreakEvent(lv, "down"))
            # range edges, measured on the range as it stood BEFORE this bar
            pr = self.range
            if pr and pr.width_atr <= cfg.range_max_width_atr:
                if bar.c > pr.high + buf:
                    events.append(BreakEvent(Level(pr.high, "range_high", idx - 1), "up"))
                elif bar.c < pr.low - buf:
                    events.append(BreakEvent(Level(pr.low, "range_low", idx - 1), "down"))

        # range over the last N bars (including this one)
        self.bars.append(bar)
        self.prev_range = self.range
        if atr and len(self.bars) == self.bars.maxlen:
            h = max(b.h for b in self.bars)
            l = min(b.l for b in self.bars)
            self.range = RangeInfo(h, l, (h - l) / atr)
        self.prev_close = bar.c
        return events

    # ── queries ─────────────────────────────────────────────────────────
    def all_levels(self, include_session: bool = True) -> list:
        out = [(lv.price, lv.kind) for lv in self.levels]
        if include_session and self.today_h is not None:
            out += [(self.today_h, "today_high"), (self.today_l, "today_low")]
        if self.range and self.range.width_atr <= self.cfg.range_max_width_atr:
            out += [(self.range.high, "range_high"), (self.range.low, "range_low")]
        return out

    def _merged(self, items: list, atr: float) -> list:
        """Sort and merge levels closer than level_merge_atr; keeps the first kind seen."""
        items = sorted(items)
        merged = []
        for p, k in items:
            if merged and abs(p - merged[-1][0]) < self.cfg.level_merge_atr * atr:
                continue
            merged.append((p, k))
        return merged

    def resistances_above(self, price: float, atr: float, extra: list = ()) -> list:
        lim = price + self.cfg.max_level_dist_atr * atr
        return self._merged([(p, k) for p, k in list(self.all_levels()) + list(extra)
                             if price < p <= lim], atr)

    def supports_below(self, price: float, atr: float, extra: list = ()) -> list:
        lim = price - self.cfg.max_level_dist_atr * atr
        return list(reversed(self._merged([(p, k) for p, k in list(self.all_levels()) + list(extra)
                                           if lim <= p < price], atr)))

    def higher_lows(self) -> bool:
        s = list(self.swing_lows)
        return len(s) >= 2 and s[-1] > s[-2]

    def lower_highs(self) -> bool:
        s = list(self.swing_highs)
        return len(s) >= 2 and s[-1] < s[-2]

    def broken_levels(self, direction: str, since_idx: int) -> list:
        """Levels broken in `direction` at or after since_idx (role-reversal candidates)."""
        return [lv for lv in self.levels
                if lv.broken_dir == direction and lv.broken_idx is not None
                and lv.broken_idx >= since_idx]
