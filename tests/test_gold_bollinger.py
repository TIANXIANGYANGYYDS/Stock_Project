"""Closed-candle signal examples and causality invariants, without external files."""

import numpy as np
import pytest

from app.gold.bollinger import LAST_ENTRY, analyze


def series(*tail, clock=10 * 3600):
    pre = [(v, v + 0.25, v - 0.25, v) for v in (98.0, 102.0) * 16]
    o, h, lo, c = np.array([*pre, *tail]).T
    # 24 previous-session bars seed the bands. Last eight seed today's range.
    wall = 10 * 86400 + clock + 300 * np.arange(-len(c), 0)
    wall[:24] -= 86400
    start = wall - 7200
    return dict(
        open=o, high=h, low=lo, close=c, wall=wall, start=start, end=start + 300
    )


REJECT = (103.25, 105.1, 103.0, 103.4)
TURN = (103.3, 103.5, 102.4, 102.8)
DOJI = (96.4, 96.8, 95.8, 96.4)
LIFT = (96.3, 97.5, 96.2, 97.3)
PIVOT = (100, 100.3, 99.7, 100)
BREAK = (100, 101.6, 99.9, 101.4)


@pytest.mark.parametrize(
    ("bars", "name", "side", "target"),
    [
        ([REJECT, REJECT, TURN], "双上影回落", -1, "bb_middle"),
        ([REJECT, REJECT, (103.3, 103.6, 99.4, 99.8)], "冲高跌破中轨", -1, "bb_lower"),
        ([DOJI, LIFT], "下轨十字企稳", 1, "bb_middle"),
        ([PIVOT, BREAK], "中轨十字企稳", 1, "bb_upper"),
    ],
)
def test_patterns_after_close_and_mirror(bars, name, side, target):
    m = series(*bars)
    ind, result = analyze(m)
    last = int(m["end"][-1])
    assert last - 300 not in result["plans"]
    plan = result["plans"][last]
    assert plan["pattern"] == name and plan["side"] == side
    assert plan["target"] == round(100 * ind[target][-1])
    assert side * (plan["stop"] - m["close"][-1] * 100) < 0
    mirrored = dict(
        m,
        open=200 - m["open"],
        close=200 - m["close"],
        high=200 - m["low"],
        low=200 - m["high"],
    )
    other = analyze(mirrored)[1]["plans"][last]
    assert other["side"] == -side
    assert other["target"] + plan["target"] == 20000


def test_bands_reset_daily_extrema_but_keep_20_real_closes():
    m = series(REJECT, REJECT, TURN)
    m["high"][0] = 155
    early, result = analyze(m)
    assert np.isnan(early["bb_middle"][:19]).all()
    assert early["bb_middle"][19] == 100
    assert early["bb_upper"][19] == 104
    assert early["bb_lower"][19] == 96
    assert early["day_high"][23] == 155
    assert early["day_high"][24] == 98.25
    assert early["day_open"][24] == 98
    newer = series(REJECT, REJECT, TURN, (102, 180, 71, 155), clock=10 * 3600 + 300)
    newer["high"][0] = 155
    later, all_results = analyze(newer)
    for key in ("day_high", "day_low", "bb_upper", "bb_middle", "bb_lower"):
        np.testing.assert_equal(early[key], later[key][:-1])
    assert result["plans"] == {
        k: v for k, v in all_results["plans"].items() if k <= m["end"][-1]
    }
    assert result["view"]["day_high"] < all_results["view"]["day_high"]


def test_expired_setup_cannot_cross_break_or_scheduled_close():
    assert analyze(series(DOJI, LIFT, clock=LAST_ENTRY))[1]["plans"]
    assert not analyze(series(DOJI, LIFT, clock=LAST_ENTRY + 300))[1]["plans"]
    m = series(DOJI, LIFT)
    for key in ("start", "end", "wall"):
        m[key][-1] += 300
    assert not analyze(m)[1]["plans"]
    for key in ("start", "end", "wall"):
        m[key][-1] += 86400
    assert not analyze(m)[1]["plans"]


def test_day_high_and_open_can_veto_entries():
    m = series(REJECT, REJECT, TURN)
    m["high"][24] = 126
    assert not analyze(m)[1]["plans"]
    m = series(PIVOT, BREAK)
    m["open"][24] = m["high"][24] = 102
    assert not analyze(m)[1]["plans"]


def test_new_pivot_can_itself_close_above_the_old_pivot_high():
    m = series(PIVOT, (100.41, 100.65, 99.85, 100.41), BREAK)
    assert analyze(m)[1]["view"]["pattern"] == "中轨十字企稳"
