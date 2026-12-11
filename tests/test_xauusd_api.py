"""Tests for XAUUSD finalized single-strategy pure-gold-points live API."""
from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.services.xauusd_live_service import (
    PRIMARY_STRATEGY_ID,
    STRATEGY_META,
    XauusdLiveService,
    _run_pure_points_paper_engine,
)
from app.services.xauusd_tick_feed import XauusdTickFeed


def test_xauusd_single_strategy_pure_points_and_lot_scaling():
    svc = XauusdLiveService()
    listing = svc.list_strategies(sizing='lot005', period='nov_valid')
    assert listing['meta']['symbol'] == 'XAUUSD'
    assert listing['quote']['mid'] > 1000
    assert listing['quote']['ask'] - listing['quote']['bid'] == pytest.approx(0.50, abs=1e-6)
    assert len(listing['strategies']) == 1
    assert listing['strategies'][0]['id'] == PRIMARY_STRATEGY_ID
    assert len(STRATEGY_META) == 1

    s05 = svc.get_snapshot(strategy_id=PRIMARY_STRATEGY_ID, sizing='lot005', timeframe='15m', bars=400, period='nov_valid')
    s01 = svc.get_snapshot(strategy_id=PRIMARY_STRATEGY_ID, sizing='lot001', timeframe='15m', bars=400, period='nov_valid')
    s10 = svc.get_snapshot(strategy_id=PRIMARY_STRATEGY_ID, sizing='lot010', timeframe='15m', bars=400, period='nov_valid')

    assert s05['strategy']['id'] == PRIMARY_STRATEGY_ID
    assert 'MACD(8,21,5)' in s05['strategy']['params_tag']
    assert len(s05['signal_matrix']) == 6
    assert s05['candles'][-1]['close'] == pytest.approx(s05['quote']['mid'], abs=1e-6)
    assert s05['candles'][-2]['qt_mid'] is not None
    assert s05['candles'][-2]['macd_dif'] is not None
    assert s05['candles'][-2]['atr'] is not None
    assert len(s05['signal_proximity']['items']) == 5

    # Pure gold points invariant across lot sizes; USD PnL scales 1x : 5x : 10x
    assert s01['metrics']['net_points'] == pytest.approx(s05['metrics']['net_points'], abs=1e-6)
    assert s10['metrics']['net_points'] == pytest.approx(s05['metrics']['net_points'], abs=1e-6)
    assert s05['metrics']['net_pnl'] == pytest.approx(s01['metrics']['net_pnl'] * 5.0, abs=0.05)
    assert s10['metrics']['net_pnl'] == pytest.approx(s01['metrics']['net_pnl'] * 10.0, abs=0.10)

    sl_next = s05['live_execution']['risk_state']['planned_next_sl_points']
    assert 6.0 <= sl_next <= 22.0

    assert len(s05['trades']) > 0
    tr = s05['trades'][0]
    snap_1m = svc.get_snapshot(
        strategy_id=PRIMARY_STRATEGY_ID, sizing='lot005', timeframe='1m', bars=300, period='nov_valid', focus_ts=tr['entry_ts']
    )
    assert snap_1m['candles'][0]['time'] <= tr['entry_ts'] <= snap_1m['candles'][-1]['time']


def test_xauusd_router_http_endpoints_and_legacy_aliases():
    app = create_app()
    with TestClient(app) as client:
        r1 = client.get('/api/v1/xauusd/strategies?sizing=lot005&period=dec_live')
        assert r1.status_code == 200
        assert len(r1.json()['data']['strategies']) == 1

        r2 = client.get('/api/v1/xauusd/snapshot?sizing=lot005&timeframe=5m&bars=500&period=dec_live')
        assert r2.status_code == 200
        body2 = r2.json()['data']
        assert body2['strategy']['id'] == PRIMARY_STRATEGY_ID
        assert body2['metrics']['net_points'] > 0  # Dec live solid positive!

        # Legacy strategy & sizing params resolve cleanly to the single finalized strategy
        r_legacy = client.get('/api/v1/xauusd/snapshot?strategy=H_BI_ATR&sizing=eq25&timeframe=15m&period=dec_live')
        assert r_legacy.status_code == 200
        assert r_legacy.json()['data']['strategy']['id'] == PRIMARY_STRATEGY_ID

        r_bad = client.get('/api/v1/xauusd/snapshot?strategy=UNKNOWN_STRAT')
        assert r_bad.status_code == 404

        r_tick = client.get('/api/v1/xauusd/live-tick?sizing=lot005&timeframe=15m&period=dec_live')
        assert r_tick.status_code == 200
        tick_data = r_tick.json()['data']
        assert tick_data['quote']['mid'] > 1000
        assert 'is_tick_live' in tick_data['meta']


def test_second_level_intrabar_tick_ordering(tmp_path):
    """Verify chronological tick replay: hitting +16 pts first locks +3 pts before a later drop."""
    times = np.array([1700000040, 1700000100], dtype=np.int64)
    # Bar 0: opens at 3500.00 (LONG entry at 3500.25 with 0.25 half-spread)
    # In 1m OHLC alone, low=3490 would falsely look like initial SL (-10 pts),
    # but chronological ticks show price rallied to +16 pts first (locking +3 pts), then dropped to +2 pts!
    ohlc_c = np.array([
        [350000, 351700, 349000, 349500],
        [349500, 349600, 349400, 349500],
    ], dtype=np.int64)
    feats = np.full((2, 12), 300.0, dtype=np.float64)  # 5mATR = 3.00 -> SL = 9.00 pts
    events = np.array([[1700000040, 1, 0, 1]], dtype=np.int64)
    execution = np.array([0], dtype=np.int64)
    gate = np.array([True], dtype=np.bool_)

    minute_ticks = {
        1700000040: [
            (1700000045000, 351650, 351700),  # Bid 3516.50 -> profit = +16.25 pts >= 15.00 -> locks +3.00!
            (1700000055000, 350200, 350250),  # Bid 3502.00 -> profit = +1.75 pts <= +3.00 -> closes at Bid 3502.00 (+1.75 pts)
        ]
    }
    res = _run_pure_points_paper_engine(
        times, ohlc_c, feats, events, execution, gate,
        STRATEGY_META[PRIMARY_STRATEGY_ID]['spec'],
        qty_oz=5, minute_ticks=minute_ticks,
    )
    assert len(res['trades']) == 1
    tr = res['trades'][0]
    assert tr['points'] == pytest.approx(1.75, abs=1e-6)
    assert '保本' in tr['reason']

    # Also verify XauusdTickFeed ingestion + persistence
    feed = XauusdTickFeed(store_path=tmp_path / 'ticks.jsonl', auto_start=False)
    feed.ingest_tick(1796990000100, 3730.10, 3730.70, persist=True)
    latest = feed.get_latest_tick(max_age_sec=999999999)
    assert latest is not None
    assert latest['bid'] == pytest.approx(3730.10, abs=1e-6)
    assert latest['ask'] == pytest.approx(3730.70, abs=1e-6)
    assert latest['spread'] == pytest.approx(0.60, abs=1e-6)
