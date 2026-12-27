"""Incremental 5m indicators: EMA20/50, ATR14, RSI14 (Wilder), volume SMA, session VWAP.

Everything updates one closed bar at a time, so live and replay compute the
same numbers from the same stream.
"""
from collections import deque
from dataclasses import dataclass
from typing import Optional

from .candles import Bar
from .config import IntradayConfig


class EMA:
    """EMA seeded with the SMA of the first `n` values (TradingView convention)."""

    def __init__(self, n: int):
        self.n = n
        self.alpha = 2.0 / (n + 1)
        self.value: Optional[float] = None
        self._seed: list = []

    def update(self, x: float) -> Optional[float]:
        if self.value is None:
            self._seed.append(x)
            if len(self._seed) == self.n:
                self.value = sum(self._seed) / self.n
                self._seed = []
            return self.value
        self.value += self.alpha * (x - self.value)
        return self.value


class WilderMA:
    """Wilder's RMA, seeded with the SMA of the first `n` values."""

    def __init__(self, n: int):
        self.n = n
        self.value: Optional[float] = None
        self._seed: list = []

    def update(self, x: float) -> Optional[float]:
        if self.value is None:
            self._seed.append(x)
            if len(self._seed) == self.n:
                self.value = sum(self._seed) / self.n
                self._seed = []
            return self.value
        self.value = (self.value * (self.n - 1) + x) / self.n
        return self.value


@dataclass
class Features:
    ts: object
    close: float
    ema20: Optional[float]
    ema50: Optional[float]
    ema20_slope: Optional[float]      # ema20 now - ema20 `lookback` bars ago
    atr: Optional[float]
    rsi: Optional[float]
    vol_sma: Optional[float]
    vol_rel: Optional[float]
    vwap: Optional[float]
    vwap_unreliable: bool
    ready: bool


class FeatureState:
    def __init__(self, cfg: IntradayConfig):
        self.cfg = cfg
        self.ema_f = EMA(cfg.ema_fast)
        self.ema_s = EMA(cfg.ema_slow)
        self.atr = WilderMA(cfg.atr_period)
        self.rsi_up = WilderMA(cfg.rsi_period)
        self.rsi_dn = WilderMA(cfg.rsi_period)
        self.vols: deque = deque(maxlen=cfg.vol_sma_period)
        self.ema_hist: deque = deque(maxlen=cfg.ema_slope_lookback + 1)
        self.prev_close: Optional[float] = None
        self.vwap_day = None
        self.vwap_pv = 0.0
        self.vwap_v = 0.0
        self.last: Optional[Features] = None

    def update(self, bar: Bar) -> Features:
        cfg = self.cfg
        ema20 = self.ema_f.update(bar.c)
        ema50 = self.ema_s.update(bar.c)
        if ema20 is not None:
            self.ema_hist.append(ema20)
        slope = (self.ema_hist[-1] - self.ema_hist[0]
                 if len(self.ema_hist) == self.ema_hist.maxlen else None)

        if self.prev_close is None:
            tr = bar.h - bar.l
            rsi = None
        else:
            tr = max(bar.h - bar.l, abs(bar.h - self.prev_close), abs(bar.l - self.prev_close))
            ch = bar.c - self.prev_close
            up = self.rsi_up.update(max(ch, 0.0))
            dn = self.rsi_dn.update(max(-ch, 0.0))
            if up is None or dn is None:
                rsi = None
            elif dn == 0:
                rsi = 100.0
            else:
                rsi = 100.0 - 100.0 / (1.0 + up / dn)
        atr = self.atr.update(tr)
        self.prev_close = bar.c

        vol_sma = sum(self.vols) / len(self.vols) if len(self.vols) == self.vols.maxlen else None
        vol_rel = bar.v / vol_sma if vol_sma else None   # vs the PRIOR 20 bars
        self.vols.append(bar.v)

        # session VWAP, reset at 00:00 UTC
        day = bar.ts.date()
        if day != self.vwap_day:
            self.vwap_day = day
            self.vwap_pv = 0.0
            self.vwap_v = 0.0
        tp = (bar.h + bar.l + bar.c) / 3.0
        self.vwap_pv += tp * bar.v
        self.vwap_v += bar.v
        vwap = self.vwap_pv / self.vwap_v if self.vwap_v > 0 else None
        mins_since_reset = bar.close_ts.hour * 60 + bar.close_ts.minute
        if bar.close_ts.date() != day:          # the 23:55 bar closes at 00:00 next day
            mins_since_reset = 24 * 60
        vwap_unreliable = mins_since_reset < cfg.vwap_unreliable_minutes

        ready = None not in (ema20, ema50, slope, atr, rsi, vol_sma)
        self.last = Features(bar.ts, bar.c, ema20, ema50, slope, atr, rsi,
                             vol_sma, vol_rel, vwap, vwap_unreliable, ready)
        return self.last
