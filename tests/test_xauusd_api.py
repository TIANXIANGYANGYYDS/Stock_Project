"""Tests for XAUUSD finalized single-strategy pure-gold-points live API."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.services.xauusd_live_service import PRIMARY_STRATEGY_ID, STRATEGY_META, XauusdLiveService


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
