"""Synthetic Bid bars and ordered Bid/Ask observations only."""

import numpy as np
import pytest

from app.gold.bollinger_engine import run


M = 15 * 3600 + 55 * 60  # 23:55 Beijing on the epoch date
LONG = dict(side=1, stop=199900, target=200100, pattern="多头吞没")
SHORT = dict(side=-1, stop=200100, target=199900, pattern="空头吞没")
FLAT = (200000,) * 4


def tick(seconds, bid, spread=8):
    return ((M + seconds) * 1000, bid, bid + spread)


@pytest.mark.parametrize(
    "plan, entry, stop", [(LONG, 2000.30, 1999), (SHORT, 2000, 2001)]
)
def test_ambiguous_bar_stops_first_and_only_one_spread(plan, entry, stop):
    result = run(np.array([M]), np.array([[200000, 200200, 199800, 200000]]), {M: plan})
    (trade,) = result["trades"]
    assert trade["entry_ts"] == trade["exit_ts"] == M
    assert trade["entry_price"] == entry
    assert trade["exit_price"] == trade["initial_stop_price"] == stop
    assert trade["reason"] == "形态止损"
    assert trade["mfe_points"] == 0
    assert trade["points"] == trade["pnl_usd"] == round(-abs(entry - stop), 2)
    assert (
        trade["pattern"] == plan["pattern"]
        and trade["target_price"] == plan["target"] / 100
    )
    assert result["position"] is None


@pytest.mark.parametrize(
    "plan, high, low, points",
    [(LONG, 200200, 200000, 0.7), (SHORT, 200000, 199870, 1.0)],
)
def test_target_is_absolute_exit_price_and_mfe_ends_at_fill(plan, high, low, points):
    result = run(np.array([M]), np.array([[200000, high, low, 200000]]), {M: plan})
    (trade,) = result["trades"]
    assert trade["reason"] == "轨道止盈"
    assert trade["exit_price"] == trade["target_price"]
    assert trade["mfe_points"] == trade["points"] == points


@pytest.mark.parametrize(
    "plan, bid, fill", [(LONG, 199850, 1998.5), (SHORT, 199830, 1998.6)]
)
def test_gap_fills_first_available_quote_before_intrabar_extremes(plan, bid, fill):
    bars = np.array([FLAT, [bid, 200500, 199500, 200000]])
    result = run(np.array([M, M + 300]), bars, {M: plan, M + 300: LONG})
    (trade,) = result["trades"]
    assert trade["exit_ts"] == M + 300 and trade["exit_price"] == fill
    assert result["metrics"]["trading_days"] == 2
    assert result["position"] is None
    assert result["points_curve"][0] == -30


@pytest.mark.parametrize("offsets", [{}, {M: -1}, {M: 2}])
def test_no_valid_offset_or_later_matching_minute_cannot_enter(offsets):
    ticks = {M: [tick(1, 200000)], M + 60: [tick(61, 200000)]}
    result = run(
        np.array(list(ticks)),
        None,
        {M: LONG},
        ticks=ticks,
        offsets={**offsets, M + 60: 0},
    )
    assert not result["trades"] and not result["position"]
    assert list(result["curve"]) == [100000, 100000]


@pytest.mark.parametrize(
    "plan, bid", [(LONG, 199900), (LONG, 200095), (SHORT, 199900), (SHORT, 200092)]
)
def test_if_either_side_touches_or_passes_level_at_entry_do_not_retry(plan, bid):
    ticks = {M: [tick(2, 200000), tick(4, bid), tick(7, 200000)]}
    result = run(np.array([M]), None, {M: plan}, ticks=ticks, offsets={M: 1})
    assert not result["trades"] and not result["position"]
    assert result["metrics"]["margin_skips"] == 0


@pytest.mark.parametrize(
    "plan, entry, fill", [(LONG, 2000.13, 2001.25), (SHORT, 2000.0, 2001.42)]
)
def test_execute_at_offset_and_exit_at_first_observed_crossing(plan, entry, fill):
    ticks = {
        M: [
            tick(1, 199000),
            tick(12, 200000, 13),
            tick(18, 200125, 17),
            tick(19, 199000),
        ]
    }
    result = run(np.array([M]), None, {M: plan}, ticks=ticks, offsets={M: 1})
    (trade,) = result["trades"]
    assert (trade["entry_ts"], trade["exit_ts"]) == (M + 12, M + 18)
    assert (trade["entry_price"], trade["exit_price"]) == (entry, fill)
    assert trade["holding_min"] == 0.1
    assert trade["trade_uid"] == f"BBM5_V1-{M + 12}-1"
    assert trade["sub_strategy"] == "M5 布林带"


def test_existing_position_protected_before_offset_and_consumes_minute():
    ticks = {M: [tick(2, 200000)], M + 300: [tick(301, 199860), tick(303, 200000)]}
    result = run(
        np.array(list(ticks)),
        None,
        {M: LONG, M + 300: SHORT},
        ticks=ticks,
        offsets={M: 0, M + 300: 1},
    )
    (trade,) = result["trades"]
    assert trade["exit_ts"] == M + 301
    assert result["position"] is None
    assert list(result["balance_curve"]) == [100000, 99852]
    assert list(result["points_curve"]) == [-8, -148]
    assert result["metrics"]["max_dd_points"] == 1.48
    assert result["metrics"]["max_dd_pct"] == 0.15


@pytest.mark.parametrize("elapsed", [3600, 86400])
def test_timeout_from_confirmation_minute_on_first_available_quote(elapsed):
    ticks = {
        M: [tick(58, 200000)],
        M + 3540: [tick(3599, 199980)],
        M + elapsed: [tick(elapsed + 1, 199955, 21)],
    }
    result = run(np.array(list(ticks)), None, {M: SHORT}, ticks=ticks, offsets={M: 0})
    (trade,) = result["trades"]
    assert trade["exit_ts"] == M + elapsed + 1
    assert trade["exit_price"] == 1999.76
    assert "60 分钟" in trade["reason"]


def test_margin_includes_spread_and_allows_exact_threshold():
    limit = (100000 - 30) * 500
    plan = dict(LONG, stop=limit - 100, target=limit + 100)
    prices = np.array([(limit - 29,) * 4, (limit - 30,) * 4])
    result = run(np.array([M, M + 300]), prices, {M: plan, M + 300: plan})
    assert result["metrics"]["margin_skips"] == 1
    assert result["metrics"]["first_margin_skip_bj"] == "1970-01-01 23:55"
    assert result["position"]["entry_ts"] == M + 300
    assert result["position"]["floating_pnl_usd"] == -0.30


def test_checkpoint_replays_open_minute_without_leaking_old_exits_or_mfe():
    ticks = {
        M: [tick(2, 200000), tick(3, 200100)],
        M + 300: [tick(305, 200000)],
        M + 360: [tick(361, 199800)],
    }
    plans = {M: LONG, M + 300: SHORT}
    state = {}
    first = run(
        np.array(list(ticks)),
        None,
        plans,
        ticks=ticks,
        offsets={M: 0, M + 300: 0},
        checkpoint=state,
    )
    assert len(first["trades"]) == 2

    ticks[M + 360] = [tick(361, 199930)]
    resumed = run(
        np.array(list(ticks)),
        None,
        {},
        ticks={M + 360: ticks[M + 360]},
        checkpoint=state,
    )
    pos = resumed["position"]
    assert pos["pattern"] == SHORT["pattern"] and pos["target_price"] == 1999
    assert pos["mfe_points"] == pos["floating_points"] == 0.62
    assert pos["current_stop_price"] == pos["initial_stop_price"] == 2001
    assert not pos["trail_active"]

    ticks[M + 420] = [tick(421, 200150)]
    baseline = run(
        np.array(list(ticks)), None, plans, ticks=ticks, offsets={M: 0, M + 300: 0}
    )
    for _ in range(2):
        tail = {t: group for t, group in ticks.items() if t >= M + 360}
        resumed = run(np.array(list(ticks)), None, {}, ticks=tail, checkpoint=state)
        for key in ("curve", "balance_curve", "points_curve"):
            np.testing.assert_array_equal(resumed[key], baseline[key])
        for key in ("metrics", "trades", "position"):
            assert resumed[key] == baseline[key]
        assert resumed["trades"][-1]["trade_uid"] == pos["trade_uid"]
        assert len({trade["trade_uid"] for trade in resumed["trades"]}) == 2


def test_cannot_mix_replay_and_live_prices():
    with pytest.raises(ValueError):
        run(np.array([M]), np.array([FLAT]), {M: LONG}, ticks={M: [tick(1, 200000)]})
