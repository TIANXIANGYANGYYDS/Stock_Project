"""Daily reconciliation against the paper engine with in-memory quotes."""

import json
from datetime import datetime, timezone

import numpy as np
import pytest

from app.gold.daily import summarize
from app.services import xauusd_live_service as base

MIDNIGHT = int(datetime(2026, 12, 15, 16, tzinfo=timezone.utc).timestamp())
DAY = 86400


def _simulate(quotes, events, qty=1):
    ticks = {}
    for seconds, bid in quotes:
        ts = MIDNIGHT + seconds
        ticks.setdefault(ts // 60 * 60, []).append((ts * 1000, bid, bid + 8))
    minutes = np.array(sorted(ticks), dtype=np.int64)
    signals = np.array(events, dtype=np.int64).reshape(-1, 4)
    signals[:, 0] += MIDNIGHT
    run = base._run_pure_points_paper_engine(
        minutes,
        np.zeros((len(minutes), 4), dtype=np.int64),
        np.full((len(minutes), 12), 200),
        signals,
        np.searchsorted(minutes, signals[:, 0]),
        signals[:, 1] != 0,
        base.STRATEGY_META[base.PRIMARY_STRATEGY_ID]["spec"],
        qty_oz=qty,
        minute_ticks=ticks,
    )
    return minutes, run


@pytest.mark.parametrize("qty", [1, 5])
def test_midnight_reversal_and_carry_across_missing_day(qty):
    minutes, run = _simulate(
        [(-59, 200000), (-1, 200200), (0, 200100), (65, 200020), (2 * DAY, 200200)],
        [(-60, 1, 0, 1), (0, -1, -1, 1), (2 * DAY, 0, 1, 0)],
        qty,
    )
    rows = summarize(minutes, run, qty)
    json.dumps(rows, allow_nan=False)
    assert [r["date"] for r in rows] == [
        "2026-12-18",
        "2026-12-17",
        "2026-12-16",
        "2026-12-15",
    ]
    assert [r["ending_side"] for r in rows] == ["FLAT", "SHORT", "SHORT", "LONG"]
    assert [(r["opened"], r["closed"], r["wins"]) for r in rows] == [
        (0, 1, 0),
        (0, 0, 0),
        (1, 1, 1),
        (1, 0, 0),
    ]
    assert [r["closed_points"] for r in rows] == [-1.08, 0, 0.92, 0]
    assert [r["opening_float_points"] for r in rows] == [0.72, 0.72, 1.92, 0]
    assert [r["floating_points"] for r in rows] == [0, 0.72, 0.72, 1.92]
    assert [r["net_points"] for r in rows] == [-1.8, 0, -0.28, 1.92]
    for row in rows:
        assert row["net_usd"] == pytest.approx(qty * row["net_points"])
    assert sum(r["net_points"] for r in rows) == pytest.approx(
        run["metrics"]["net_points"]
    )
    assert rows[0]["end_equity"] == run["metrics"]["equity"]
    assert summarize(minutes, run, qty, as_of=MIDNIGHT - 1) == rows[-1:]


def test_first_minute_stop_and_breakeven_are_not_wins():
    minutes, run = _simulate(
        [(1, 200000), (15, 199300), (63, 199300), (137, 199308)],
        [(0, 1, 0, 1), (60, 1, 0, 1), (120, 0, -1, 0)],
    )
    (row,) = summarize(minutes, run)
    assert (row["opened"], row["closed"], row["wins"]) == (2, 2, 0)
    assert row["net_points"] == row["closed_points"] == -7.08
    assert row["ending_side"] == "FLAT"
    (early,) = summarize(minutes, run, as_of=MIDNIGHT + 63)
    assert early["closed"] == 1 and early["ending_side"] == "LONG"
    assert early["net_points"] == -7.16


def test_fresh_tick_updates_only_the_last_mark():
    minutes, run = _simulate([(-50, 200000), (-14, 199900)], [(-60, -1, 0, 1)])
    prior = summarize(minutes, run)
    tick = dict(
        is_fresh=True,
        ts=MIDNIGHT + 2,
        bid=2002,
        ask=2002.08,
        mid=2002.04,
        spread=0.08,
        source="test",
    )
    _, position, metrics = base.StrategyView._apply_live_tick_overlay(
        dict(open_24h=2000, high_24h=2000, low_24h=1999),
        run["position"],
        run["metrics"],
        "lot001",
        tick,
    )
    updated = {**run, "position": position}
    today, yesterday = summarize(minutes, updated, as_of=tick["ts"])
    assert yesterday == prior[0]
    assert today == dict(
        date="2026-12-16",
        opened=0,
        closed=0,
        wins=0,
        closed_points=0,
        floating_points=-2.08,
        opening_float_points=0.92,
        net_points=-3,
        net_usd=-3,
        end_equity=metrics["equity"],
        ending_side="SHORT",
    )
    assert today["net_points"] + yesterday["net_points"] == pytest.approx(
        metrics["net_points"]
    )
    assert summarize(minutes, run) == prior


def test_no_fills_with_and_without_minutes():
    minutes, run = _simulate([(1, 200000)], [])
    rows = summarize(minutes, run, as_of=MIDNIGHT + DAY)
    assert [r["date"] for r in rows] == ["2026-12-17", "2026-12-16"]
    for row in rows:
        assert row["opened"] == row["closed"] == row["net_points"] == 0
        assert row["ending_side"] == "FLAT"
        assert row["end_equity"] == run["metrics"]["initial_capital"]
    assert summarize(minutes[:0], run) == []
    assert summarize(minutes[:0], run, as_of=MIDNIGHT + DAY) == rows[:1]
