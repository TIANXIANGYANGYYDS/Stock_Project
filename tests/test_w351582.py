"""Offline W351582 invariants. No live feed or external database required."""

import numpy as np
import pytest

from app.services import xauusd_live_service as base


SPEC = base.STRATEGY_META["W351582"]["spec"]


def test_single_strategy_and_sizing():
    assert list(base.STRATEGY_META) == [base.PRIMARY_STRATEGY_ID] == ["W351582"]
    assert list(base.SIZING_SPECS) == ["lot001"]
    assert base.SIZING_SPECS["lot001"]["qty_oz"] == 1
    assert base.REPLAY_COST_CENTS == 30
    assert base.StrategyView(None)._paper_start(610) == 600
    with pytest.raises(ValueError):
        base.StrategyView(None)._compute_bundle("unknown", 30)


def test_q_atr_and_wilder_protection_use_distinct_seeds():
    n = 32
    close = np.full(n, 100.0)
    high, low = close + 1, close - 1
    high[0], low[0] = 116, 84
    high[-1] = 133  # OHLC4 rises to 108 while the close remains unchanged.
    bars = dict(
        start=np.arange(n) * 300,
        end=np.arange(1, n + 1) * 300,
        open=close.copy(),
        high=high,
        low=low,
        close=close,
    )
    q = base._calc_qtrend_and_macd(bars)
    protection = base._calc_regime_cols(q, 300)
    assert np.isnan(q["atr"][28]) and q["atr"][29] == 3
    assert np.isnan(protection["atr"][29]) and protection["atr"][30] == 2
    assert q["upper"][30] == pytest.approx(100 + 1.2 * 3)
    assert q["state"][-1] == 1
    close[-1] += 10
    macd = base._calc_qtrend_and_macd(bars)
    dif = 10 * (2 / 21 - 2 / 101)
    assert macd["dif"][-1] == pytest.approx(dif)
    assert macd["dea"][-1] == pytest.approx(dif * 2 / 31)


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("late", [1800, 3600, 14400])
def test_first_episode_precedes_each_large_filter_and_m30_exit_is_independent(side, late):
    t = 14400 * 50
    ends = np.arange(t - 120, t + 1801, 60)
    dif = np.full(len(ends), side, dtype=float)
    dif[[0, 3]] = 0
    ind = {
        60: dict(end=ends, state=np.full(len(ends), side), dif=dif),
        300: dict(end=np.array([t - 300]), state=np.array([side])),
        900: dict(end=np.array([t - 900]), state=np.array([side])),
    }
    for sec in (1800, 3600, 14400):
        ind[sec] = dict(
            end=np.array([t - sec, t, t + sec]),
            state=np.array([-side if late == sec else side, side, -side]),
            signal=np.array([0, side if late == sec else 0, -side]),
        )

    events, gate = base._build_strategy_events(ind, {}, SPEC, t - 120, t + 1801)
    # The missed first pulse at t-60 cannot become an entry at t.
    attempts = events[:, 1] != 0
    assert events[attempts, 0].tolist() == [t - 60, t + 120]
    assert gate[attempts].tolist() == [False, True]
    assert events[-1].tolist() == [t + 1800, 0, -side, 0]
    assert not gate[-1]
    assert base._build_strategy_events(ind, {}, SPEC, t - 60, t + 1)[0][:, 1].sum() == 0

    # UI can show 7/7 but cannot claim a fresh signal at the late confirmation.
    ind[60] = {key: arr[:3] for key, arr in ind[60].items()}
    proximity = base._build_signal_proximity(ind, 1000.0, None, {})
    assert proximity["matched"] == proximity["total"] == 7
    assert proximity["episode_active"] and not proximity["episode_fresh"]
    assert "不追入" in proximity["headline"]
    # Even if the first observed H4 is in the future it cannot authorize a trade.
    ind[14400] = dict(end=np.array([t]), state=np.array([side]))
    _, gate = base._build_strategy_events(ind, {}, SPEC, t - 120, t)
    assert gate.tolist() == [False]


@pytest.mark.parametrize("side", [1, -1])
def test_tick_protection_boundaries_and_monotone_stop(side):
    price = 100000
    # Positive moves are favorable using the actual close-out side of the quote.
    moves = (-10, 1199, 1200, 1799, 1800, 1800, 1400)
    atr5 = (100, 100, 100, 100, 200, 900, 900)
    times = np.arange(60, 60 * (len(moves) + 1), 60)
    ticks = {}
    for t, move in zip(times, moves):
        bid = price + side * move - (10 if side == -1 else 0)
        ticks[int(t)] = [(int(t) * 1000, bid, bid + 10)]
    features = np.full((len(moves), 8), 1000.0)  # M15 must not affect protection.
    features[:, 0] = features[:, 6] = atr5

    def simulate(count):
        return base._run_pure_points_paper_engine(
            times[:count],
            np.zeros((count, 4)),
            features[:count],
            np.array([[60, side, 0, 1]]),
            np.array([0]),
            np.array([True]),
            SPEC,
            qty_oz=1,
            minute_ticks=ticks,
        )

    for n, locked in enumerate([-6, -6, 2, 2, 14, 14], start=1):
        pos = simulate(n)["position"]
        assert pos["locked_points"] == locked
        assert pos["trail_active"] == (n >= 5)
    result = simulate(7)
    assert result["risk_state"]["planned_next_sl_points"] == 18
    assert result["position"] is None
    assert result["trades"][0]["points"] == 14
    assert result["trades"][0]["lots"] == 0.01
