"""Tests for XAUUSD live strategy monitoring & paper execution API."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.services.xauusd_live_service import STRATEGY_META, XauusdLiveService


def test_xauusd_service_live_snapshot_all_strategies():
    svc = XauusdLiveService()
    listing = svc.list_strategies(sizing='eq25', window_days=14)
    assert listing['meta']['symbol'] == 'XAUUSD'
    assert listing['quote']['mid'] > 1000
    assert listing['quote']['ask'] - listing['quote']['bid'] == pytest.approx(0.50, abs=1e-6)
    assert len(listing['strategies']) == len(STRATEGY_META)

    for sid in STRATEGY_META:
        snap = svc.get_snapshot(strategy_id=sid, sizing='eq25', timeframe='15m', bars=120, window_days=14)
        assert snap['strategy']['id'] == sid
        assert len(snap['signal_matrix']) == 6
        assert len(snap['regime_states']) == 4
        assert len(snap['candles']) > 20
        assert len(snap['equity_curve']) > 10
        assert 'sharpe' in snap['metrics']
        assert 'avg_hold_min' in snap['metrics']
        if sid == 'PORT_ALL_4WAY':
            assert len(snap['live_execution']['sub_positions']) == 4


def test_xauusd_router_http_endpoints():
    app = create_app()
    with TestClient(app) as client:
        r1 = client.get('/api/v1/xauusd/strategies?sizing=eq25&window_days=14')
        assert r1.status_code == 200
        body1 = r1.json()['data']
        assert len(body1['strategies']) == 4

        r2 = client.get('/api/v1/xauusd/snapshot?strategy=H_BI_OPT&sizing=eq25&timeframe=15m&bars=120&window_days=14')
        assert r2.status_code == 200
        body2 = r2.json()['data']
        assert body2['strategy']['id'] == 'H_BI_OPT'
        assert body2['timeframe'] == '15m'

        r_bad = client.get('/api/v1/xauusd/snapshot?strategy=UNKNOWN_STRAT')
        assert r_bad.status_code == 404
