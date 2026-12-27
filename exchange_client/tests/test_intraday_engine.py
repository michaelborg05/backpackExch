"""Unit tests for the pure intraday modules (no DB, no exchange).

Run: python tests/test_intraday_engine.py
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from intraday.candles import Bar, Resampler
from intraday.config import IntradayConfig
from intraday.exits import manage_bar, open_trade, trade_result
from intraday.features import EMA, FeatureState, Features
from intraday.gate import ExitPlan, build_plan, recheck_after_fill, time_block
from intraday.levels import LevelBook, SwingTracker, round_levels_near
from intraday.patterns import (is_bearish_engulfing, is_bullish_engulfing, is_hammer,
                               is_shooting_star, rejection_pattern)
from intraday.setups import BreakoutRetestMachine, FailedBreakoutMachine, PullbackMachine

T0 = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)   # 13:00 AEDT: inside trading hours


def bar(i, o, h, l, c, v=100.0, minutes=5):
    return Bar(T0 + timedelta(minutes=minutes * i), o, h, l, c, v, minutes)


def feat(atr=1.0, **kw):
    base = dict(ts=T0, close=100.0, ema20=100.0, ema50=100.0, ema20_slope=0.1, atr=atr, rsi=50.0,
                vol_sma=100.0, vol_rel=1.0, vwap=100.0, vwap_unreliable=False, ready=True)
    base.update(kw)
    return Features(**base)


# ── patterns ────────────────────────────────────────────────────────────
def test_patterns():
    assert is_hammer(bar(0, 100.0, 100.3, 98.0, 100.2))           # long lower wick, close near high
    assert not is_hammer(bar(0, 100.0, 101.0, 99.8, 100.9))       # no lower wick
    # the ZEC lesson: big red candle with a short wick is not a hammer
    assert not is_hammer(bar(0, 806.1, 806.3, 804.8, 805.2))
    assert is_shooting_star(bar(0, 100.0, 102.0, 99.7, 99.8))
    prev = bar(0, 101.0, 101.2, 99.9, 100.0)                      # red, body 1.0
    assert is_bullish_engulfing(bar(1, 99.9, 101.4, 99.8, 101.2), prev)
    assert not is_bullish_engulfing(bar(1, 100.0, 100.8, 99.9, 100.6), prev)   # body too small
    prev_g = bar(0, 100.0, 101.1, 99.9, 101.0)
    assert is_bearish_engulfing(bar(1, 101.1, 101.2, 99.7, 99.9), prev_g)
    assert rejection_pattern(bar(0, 100.0, 100.3, 98.0, 100.2), None, "long") == "hammer"
    assert rejection_pattern(bar(0, 100.0, 100.3, 98.0, 100.2), None, "short") is None
    print("  ok patterns")


# ── resampler ───────────────────────────────────────────────────────────
def test_resampler_emits_only_closed_bars():
    rs = Resampler(60)
    out = []
    for i in range(24):                       # 2h of 5m bars starting on the hour
        out += rs.update(bar(i, 100 + i, 101 + i, 99 + i, 100.5 + i, v=1))
    assert len(out) == 2, out
    h1 = out[0]
    assert h1.ts == T0 and h1.o == 100 and h1.c == 111.5 and h1.h == 112 and h1.l == 99 and h1.v == 12
    # a gap: the period that never saw its last bar is still emitted
    rs2 = Resampler(60)
    rs2.update(bar(0, 1, 1, 1, 1))
    got = rs2.update(bar(13, 2, 2, 2, 2))     # jumps into the next hour
    assert len(got) == 1 and got[0].ts == T0
    print("  ok resampler")


# ── features ────────────────────────────────────────────────────────────
def test_ema_seed_and_update():
    e = EMA(3)
    assert e.update(1) is None and e.update(2) is None
    assert e.update(3) == 2.0                 # SMA seed
    assert abs(e.update(4) - 3.0) < 1e-12     # 2 + 0.5*(4-2)
    print("  ok ema")


def test_vwap_resets_at_utc_midnight_and_flags_unreliable():
    cfg = IntradayConfig()
    fs = FeatureState(cfg)
    day0 = datetime(2026, 12, 1, 23, 50, tzinfo=timezone.utc)
    f1 = fs.update(Bar(day0, 100, 100, 100, 100, 10))
    f2 = fs.update(Bar(day0 + timedelta(minutes=5), 200, 200, 200, 200, 10))   # 23:55, closes 00:00
    assert abs(f2.vwap - 150) < 1e-9 and not f2.vwap_unreliable
    f3 = fs.update(Bar(day0 + timedelta(minutes=10), 300, 300, 300, 300, 10))  # 00:00 new session
    assert f3.vwap == 300 and f3.vwap_unreliable
    t = day0 + timedelta(minutes=10)
    for k in range(1, 9):
        f = fs.update(Bar(t + timedelta(minutes=5 * k), 300, 300, 300, 300, 10))
    assert not f.vwap_unreliable              # bar closing 00:45 onwards is reliable
    print("  ok vwap reset")


# ── levels ──────────────────────────────────────────────────────────────
def test_swing_confirmed_only_after_n_bars():
    st = SwingTracker(3)
    highs = [1, 2, 3, 9, 3, 2, 1]
    res = []
    for i, h in enumerate(highs):
        hi, _ = st.update(bar(i, h, h, h - 0.5, h), i)
        res.append(hi)
    assert all(r is None for r in res[:-1])   # not visible before the 3 right-hand bars close
    assert res[-1][0] == 9 and res[-1][1] == 3
    print("  ok swing no-lookahead")


def test_round_levels():
    lv = round_levels_near(61.0, 4.0)          # step 10 -> half-steps of 5
    assert 60.0 in lv and 65.0 in lv and 70.0 not in lv
    assert 700.0 in round_levels_near(703.0, 20.0)
    print("  ok round levels")


def test_break_requires_close_not_wick():
    cfg = IntradayConfig()
    book = LevelBook(cfg)
    book._add(801.0, "swing_low", 0)
    book.prev_close = 803.0
    # ZEC lesson: wick to 799 but close 801.5 -> no break
    ev = book.update(bar(5, 802.0, 802.5, 799.0, 801.5), 4.0, 5, [])
    assert not [e for e in ev if e.level.kind == "swing_low"]
    ev = book.update(bar(6, 801.5, 801.6, 799.0, 800.0), 4.0, 6, [])   # close 1.0 below, > 0.4 buffer
    assert [e for e in ev if e.level.kind == "swing_low" and e.direction == "down"]
    print("  ok break needs a close")


# ── setups ──────────────────────────────────────────────────────────────
def test_breakout_retest_triggers_and_missed():
    cfg = IntradayConfig()
    f = feat(atr=1.0)
    m = BreakoutRetestMachine("k", "long", 100.0, "swing_high", 0.15, 0, cfg)
    assert m.step(bar(1, 100.4, 100.6, 100.3, 100.5), None, f, 1) is None and m.state == "BROKEN"
    assert m.step(bar(2, 100.5, 100.6, 100.1, 100.2), None, f, 2) is None and m.state == "RETESTING"
    t = m.step(bar(3, 100.4, 100.55, 99.95, 100.5), None, f, 3)          # hammer, close > level
    assert t and t.pattern == "hammer" and m.state == "TRIGGERED"
    assert t.stop_anchor == 99.95
    # ran > 1 ATR before any retest -> MISSED (final)
    m2 = BreakoutRetestMachine("k2", "long", 100.0, "swing_high", 0.15, 0, cfg)
    m2.step(bar(1, 100.4, 101.3, 100.3, 101.2), None, f, 1)
    assert m2.state == "MISSED"
    print("  ok breakout retest / missed")


def test_pullback_invalidates_on_close_through():
    cfg = IntradayConfig()
    f = feat(atr=1.0)
    m = PullbackMachine("p", "long", 100.0, "ema20", 0.15, 0, cfg)
    m.step(bar(1, 100.2, 100.3, 99.7, 99.7), None, f, 1)                  # close 99.7 < 99.85-0.1
    assert m.state == "INVALIDATED"
    m = PullbackMachine("p", "long", 100.0, "ema20", 0.15, 0, cfg)
    t = m.step(bar(1, 100.1, 100.3, 99.5, 100.25), None, f, 1)            # hammer back above zone
    assert t and m.state == "TRIGGERED" and abs(t.invalidation_level - 99.75) < 1e-9
    print("  ok pullback")


def test_failed_breakout_trap():
    cfg = IntradayConfig()
    f = feat(atr=1.0)
    m = FailedBreakoutMachine("f", "long", 100.0, "swing_low", 0.15, 0, cfg)
    m.trap_extreme = 99.4
    m.step(bar(1, 99.6, 99.8, 99.2, 99.7), None, f, 1)                    # still below, extreme 99.2
    m.step(bar(2, 99.7, 100.4, 99.6, 100.3), None, f, 2)                  # closes back above
    assert m.state == "RECLAIMED" and m.trap_extreme == 99.2
    t = m.step(bar(3, 100.2, 100.45, 99.9, 100.4), None, f, 3)            # hammer retest
    assert t and t.stop_anchor == 99.2
    print("  ok failed breakout")


def test_require_pattern_false_is_any_candle_control():
    cfg = IntradayConfig(require_pattern=False)
    m = PullbackMachine("p", "long", 100.0, "ema20", 0.15, 0, cfg)
    t = m.step(bar(1, 99.95, 100.4, 99.9, 100.3), None, feat(), 1)        # plain green close
    assert t and t.pattern == "any_candle"
    print("  ok any-candle control")


# ── gate ────────────────────────────────────────────────────────────────
class _Book:
    def __init__(self, above=(), below=()):
        self.a, self.b = list(above), list(below)

    def resistances_above(self, price, atr, extra=()):
        return sorted([x for x in self.a + list(extra) if x[0] > price])

    def supports_below(self, price, atr, extra=()):
        return sorted([x for x in self.b + list(extra) if x[0] < price], reverse=True)


def _trig(**kw):
    from intraday.setups import Trigger
    base = dict(setup_type="pullback", direction="long", idx=1,
                bar=bar(1, 100.0, 100.4, 99.6, 100.3), pattern="hammer", level=100.0,
                level_kind="ema20", zone_lo=99.85, zone_hi=100.15, invalidation_level=99.75,
                stop_anchor=None)
    base.update(kw)
    return Trigger(**base)


def test_gate_stop_targets_rr():
    cfg = IntradayConfig()
    f = feat(atr=1.0)
    # stop = 99.6 - 0.25 = 99.35 ; risk 0.95 ; TP1 = 102 - 0.1 = 101.9 (rr 1.68); TP2 = 104 - 0.1
    plan, rej = build_plan(_trig(), f, _Book(above=[(102.0, "swing_high"), (104.0, "pdh")]), cfg)
    assert rej is None, rej
    assert abs(plan.sl_price - 99.35) < 1e-9 and abs(plan.tp1_price - 101.9) < 1e-9
    assert abs(plan.tp2_price - 103.9) < 1e-9 and plan.tp1_fraction == 0.5
    assert abs(plan.rr_blended - 0.5 * (1.6 / 0.95 + 3.6 / 0.95)) < 1e-9
    # a level right above caps TP1 -> rejected on R:R
    _, rej = build_plan(_trig(), f, _Book(above=[(101.0, "swing_high")]), cfg)
    assert rej in ("rr_tp1", "rr_blended")
    # no level at all -> no target
    assert build_plan(_trig(), f, _Book(), cfg)[1] == "no_target"
    # structural anchor farther than the candle extreme moves the stop
    plan, _ = build_plan(_trig(stop_anchor=99.0), f, _Book(above=[(104.0, "x"), (106.0, "y")]), cfg)
    assert abs(plan.sl_price - 98.75) < 1e-9 and "stop_at_structure" in plan.notes
    print("  ok gate")


def test_recheck_after_fill():
    cfg = IntradayConfig()
    plan, _ = build_plan(_trig(), feat(), _Book(above=[(102.0, "a"), (104.0, "b")]), cfg)
    assert recheck_after_fill(plan, 100.35, cfg)[0]
    assert recheck_after_fill(plan, 101.2, cfg)[1] == "stale"
    assert recheck_after_fill(plan, 99.3, cfg)[1] == "fill_beyond_stop"
    print("  ok recheck after fill")


def test_time_block():
    cfg = IntradayConfig()
    # 22:00 AEDT = 11:00 UTC -> after cutoff; 13:00 AEDT -> fine; xx:00 close -> funding
    assert time_block(datetime(2026, 12, 1, 11, 5, tzinfo=timezone.utc), cfg) == "after_cutoff"
    assert time_block(datetime(2026, 12, 1, 2, 30, tzinfo=timezone.utc), cfg) is None
    assert time_block(datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc), cfg) == "funding_window"
    print("  ok time block")


# ── exits ───────────────────────────────────────────────────────────────
def _plan():
    return ExitPlan("pullback", "long", 100.0, 99.0, 102.0, 0.5, 104.0, 102.0, 99.5,
                    1.0, 2.0, 3.0, "a", "b", 1.0)


def test_exits_tp1_then_breakeven():
    cfg = IntradayConfig()
    t = open_trade(_plan(), 100.0, 0, T0)
    manage_bar(t, bar(1, 100.0, 102.2, 99.8, 101.8), 1, cfg)
    assert t.tp1_done and t.stop == 100.0 and abs(t.open_frac - 0.5) < 1e-12
    manage_bar(t, bar(2, 101.8, 101.9, 99.9, 100.2), 2, cfg)               # back to BE
    assert t.done and t.fills[-1][2] == "BREAKEVEN"
    r = trade_result(t, 0.0)
    assert abs(r["gross_r"] - 1.0) < 1e-9                                  # 0.5 * 2R + 0.5 * 0
    print("  ok tp1 + breakeven")


def test_exits_stop_before_target_same_bar_and_invalidation():
    cfg = IntradayConfig()
    t = open_trade(_plan(), 100.0, 0, T0)
    manage_bar(t, bar(1, 100.0, 102.5, 98.5, 101.0), 1, cfg)               # touches both
    assert t.done and t.fills[0][2] == "STOP_LOSS"
    t = open_trade(_plan(), 100.0, 0, T0)
    manage_bar(t, bar(1, 100.0, 100.2, 99.3, 99.4), 1, cfg)                # close below 99.5
    assert t.done and t.fills[0][2] == "INVALIDATION" and t.fills[0][1] == 99.4
    r = trade_result(t, 0.05)
    assert r["net_pct"] < r["gross_pct"]
    print("  ok stop-first + invalidation exit")


if __name__ == "__main__":
    for fn in [test_patterns, test_resampler_emits_only_closed_bars, test_ema_seed_and_update,
               test_vwap_resets_at_utc_midnight_and_flags_unreliable,
               test_swing_confirmed_only_after_n_bars, test_round_levels,
               test_break_requires_close_not_wick, test_breakout_retest_triggers_and_missed,
               test_pullback_invalidates_on_close_through, test_failed_breakout_trap,
               test_require_pattern_false_is_any_candle_control, test_gate_stop_targets_rr,
               test_recheck_after_fill, test_time_block, test_exits_tp1_then_breakeven,
               test_exits_stop_before_target_same_bar_and_invalidation]:
        fn()
    print("\nALL INTRADAY ENGINE TESTS PASSED")
