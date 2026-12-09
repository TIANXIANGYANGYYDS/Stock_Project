"""Tests for XAUUSD pure-gold-points live strategy monitoring & paper execution API."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.services.xauusd_live_service import STRATEGY_META, XauusdLiveService


def test_xauusd_service_pure_points_and_lot_scaling():
    svc = XauusdLiveService()
    listing = svc.list_strategies(sizing='lot005', period='nov_valid')
    assert listing['meta']['symbol'] == 'XAUUSD'
    assert listing['meta']['period'] == 'nov_valid'
    assert listing['quote']['mid'] > 1000
    assert listing['quote']['ask'] - listing['quote']['bid'] == pytest.approx(0.50, abs=1e-6)
    assert len(listing['strategies']) == len(STRATEGY_META)

    for sid in STRATEGY_META:
        s05 = svc.get_snapshot(strategy_id=sid, sizing='lot005', timeframe='15m', bars=400, period='nov_valid')
        s01 = svc.get_snapshot(strategy_id=sid, sizing='lot001', timeframe='15m', bars=400, period='nov_valid')
        s10 = svc.get_snapshot(strategy_id=sid, sizing='lot010', timeframe='15m', bars=400, period='nov_valid')

        assert s05['strategy']['id'] == sid
        assert len(s05['signal_matrix']) == 6
        assert len(s05['candles']) > 20
        assert s05['candles'][-1]['close'] == pytest.approx(s05['quote']['mid'], abs=1e-6)

        # Pure gold points must be 100% invariant across lot sizes, while USD PnL scales 1x : 5x : 10x!
        assert s01['metrics']['net_points'] == pytest.approx(s05['metrics']['net_points'], abs=1e-6)
        assert s10['metrics']['net_points'] == pytest.approx(s05['metrics']['net_points'], abs=1e-6)
        assert s05['metrics']['net_pnl'] == pytest.approx(s01['metrics']['net_pnl'] * 5.0, abs=0.05)
        assert s10['metrics']['net_pnl'] == pytest.approx(s01['metrics']['net_pnl'] * 10.0, abs=0.10)

        # 3.0x5mATR initial stop points clamped strictly to [6.00, 18.00]
        sl_next = s05['live_execution']['risk_state']['planned_next_sl_points']
        assert 6.0 <= sl_next <= 18.0

        if s05['trades']:
            tr = s05['trades'][0]
            assert 'points' in tr
            assert 'initial_stop_points' in tr
            assert 'mfe_points' in tr
            snap_1m = svc.get_snapshot(
                strategy_id=sid, sizing='lot005', timeframe='1m', bars=300, period='nov_valid', focus_ts=tr['entry_ts']
            )
            c_min = snap_1m['candles'][0]['time']
            c_max = snap_1m['candles'][-1]['time']
            assert c_min <= tr['entry_ts'] <= c_max


def test_xauusd_router_http_endpoints_and_legacy_aliases():
    app = create_app()
    with TestClient(app) as client:
        r1 = client.get('/api/v1/xauusd/strategies?sizing=lot005&period=dec_live')
        assert r1.status_code == 200
        assert len(r1.json()['data']['strategies']) == 4

        r2 = client.get('/api/v1/xauusd/snapshot?strategy=H_BI_ATR&sizing=lot005&timeframe=5m&bars=500&period=nov_valid')
        assert r2.status_code == 200
        body2 = r2.json()['data']
        assert body2['strategy']['id'] == 'H_BI_ATR'
        assert body2['strategy']['usd_per_point'] == 5.0
        assert body2['candles'][-1]['close'] == pytest.approx(body2['quote']['mid'], abs=1e-6)

        # Legacy query params from pre-reload tabs must still resolve cleanly without 404/422
        r_legacy = client.get('/api/v1/xauusd/snapshot?strategy=H_BI_OPT&sizing=eq25&timeframe=15m&period=dec_live')
        assert r_legacy.status_code == 200
        assert r_legacy.json()['data']['strategy']['id'] == 'H_BI_ATR'

        r_bad = client.get('/api/v1/xauusd/snapshot?strategy=UNKNOWN_STRAT')
        assert r_bad.status_code == 404
