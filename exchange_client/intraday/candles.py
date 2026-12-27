"""Bar type and UTC-aligned resampling of a closed 5m stream into higher timeframes."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime          # bar OPEN time, UTC
    o: float
    h: float
    l: float
    c: float
    v: float
    minutes: int = 5

    @property
    def close_ts(self) -> datetime:
        return self.ts + timedelta(minutes=self.minutes)

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def range(self) -> float:
        return self.h - self.l

    @property
    def upper_wick(self) -> float:
        return self.h - max(self.o, self.c)

    @property
    def lower_wick(self) -> float:
        return min(self.o, self.c) - self.l

    @property
    def is_green(self) -> bool:
        return self.c > self.o

    @property
    def is_red(self) -> bool:
        return self.c < self.o


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class Resampler:
    """Aggregates closed lower-TF bars into `minutes`-wide bars aligned to UTC.

    `update(bar)` returns the higher-TF bars completed by this input (usually
    zero or one; two only around a data gap). Only closed bars ever leave this
    class, so nothing downstream can see a partial higher-TF candle.
    """

    def __init__(self, minutes: int):
        self.minutes = minutes
        self._cur: Optional[dict] = None
        self._cur_start: Optional[datetime] = None

    def _period_start(self, ts: datetime) -> datetime:
        secs = int((ts - _EPOCH).total_seconds())
        p = self.minutes * 60
        return _EPOCH + timedelta(seconds=secs - secs % p)

    def update(self, bar: Bar) -> list:
        start = self._period_start(bar.ts)
        out = []
        if self._cur_start is not None and start != self._cur_start:
            # data gap: previous period never saw its last bar; emit it anyway
            out.append(self._emit())
        if self._cur_start is None:
            self._cur_start = start
            self._cur = {"o": bar.o, "h": bar.h, "l": bar.l, "c": bar.c, "v": bar.v}
        else:
            cur = self._cur
            cur["h"] = max(cur["h"], bar.h)
            cur["l"] = min(cur["l"], bar.l)
            cur["c"] = bar.c
            cur["v"] += bar.v
        if bar.close_ts >= start + timedelta(minutes=self.minutes):
            out.append(self._emit())
        return out

    def _emit(self) -> Bar:
        c = self._cur
        b = Bar(self._cur_start, c["o"], c["h"], c["l"], c["c"], c["v"], self.minutes)
        self._cur = None
        self._cur_start = None
        return b
