"""Exact candle-pattern definitions (spec §4). Evaluated on CLOSED bars only."""
from typing import Optional

from .candles import Bar


def _close_pos(b: Bar) -> float:
    """Where the close sits in the bar's range: 0 = low, 1 = high."""
    return (b.c - b.l) / b.range if b.range > 0 else 0.5


def is_hammer(b: Bar) -> bool:
    return (b.range > 0 and b.lower_wick >= b.body and b.lower_wick >= 0.5 * b.range
            and _close_pos(b) >= 0.6)


def is_shooting_star(b: Bar) -> bool:
    return (b.range > 0 and b.upper_wick >= b.body and b.upper_wick >= 0.5 * b.range
            and _close_pos(b) <= 0.4)


def is_bullish_engulfing(b: Bar, prev: Optional[Bar]) -> bool:
    return (prev is not None and b.is_green and prev.is_red
            and b.c >= prev.o and b.body >= prev.body)


def is_bearish_engulfing(b: Bar, prev: Optional[Bar]) -> bool:
    return (prev is not None and b.is_red and prev.is_green
            and b.c <= prev.o and b.body >= prev.body)


def is_strong_close(b: Bar, direction: str) -> bool:
    if b.range <= 0 or b.body < 0.6 * b.range:
        return False
    return b.is_green if direction == "long" else b.is_red


def rejection_pattern(b: Bar, prev: Optional[Bar], direction: str) -> Optional[str]:
    """The confirming pattern for `direction`, or None. Hammer/star wins over engulfing."""
    if direction == "long":
        if is_hammer(b):
            return "hammer"
        if is_bullish_engulfing(b, prev):
            return "bullish_engulfing"
    else:
        if is_shooting_star(b):
            return "shooting_star"
        if is_bearish_engulfing(b, prev):
            return "bearish_engulfing"
    return None
