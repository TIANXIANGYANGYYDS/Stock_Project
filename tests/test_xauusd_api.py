"""Tests for XAUUSD live strategy monitoring & paper execution API."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.services.xauusd_live_service import STRATEGY_META, XauusdLiveService


def test_xauusd_service_live_snapshot_and_forming_bar():
    svc = XauusdLiveService()
    listing = svc.list_strategies(sizing='eq25', period='dec_live')
    assert listing['meta']['symbol'] == 'XAUUSD'
    assert listing['meta']['period'] == 'dec_live'
    assert listing['quote']['mid'] > 1000
    assert listing['quote']['ask'] - listing['quote']['bid'] == pytest.approx(0.50, abs=1e-6)
    assert len(listing['strategies']) == len(STRATEGY_META)

    for sid in STRATEGY_META:
        snap = svc.get_snapshot(strategy_id=sid, sizing='eq25', timeframe='15m', bars=400, period='dec_live')
        assert snap['strategy']['id'] == sid
        assert len(snap['signal_matrix']) == 6
        assert len(snap['candles']) > 20
        # Rightmost 15m candle close matches current live mid quote!
        assert snap['candles'][-1]['close'] == pytest.approx(snap['quote']['mid'], abs=1e-6)
        if snap['trades']:
            tr = snap['trades'][0]
            assert 'trade_uid' in tr
            assert 'initial_stop_price' in tr
            # Test focus_ts on 1m
            snap_1m = svc.get_snapshot(
                strategy_id=sid, sizing='eq25', timeframe='1m', bars=300, period='dec_live', focus_ts=tr['entry_ts']
            )
            c_min = snap_1m['candles'][0]['time']
            c_max = snap_1m['candles'][-1]['time']
            assert c_min <= tr['entry_ts'] <= c_max


def test_xauusd_router_http_endpoints():
    app = create_app()
    with TestClient(app) as client:
        r1 = client.get('/api/v1/xauusd/strategies?sizing=eq25&period=dec_live')
        assert r1.status_code == 200
        assert len(r1.json()['data']['strategies']) == 4

        r2 = client.get('/api/v1/xauusd/snapshot?strategy=H_BI_OPT&sizing=eq25&timeframe=5m&bars=500&period=nov_valid')
        assert r2.status_code == 200
        body2 = r2.json()['data']
        assert body2['strategy']['id'] == 'H_BI_OPT'
        assert body2['meta']['period'] == 'nov_valid'
        assert body2['candles'][-1]['close'] == pytest.approx(body2['quote']['mid'], abs=1e-6)

        r_bad = client.get('/api/v1/xauusd/snapshot?strategy=UNKNOWN_STRAT')
        assert r_bad.status_code == 404
