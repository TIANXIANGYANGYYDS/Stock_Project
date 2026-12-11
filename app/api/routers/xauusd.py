"""Read-only HTTP routes for live XAUUSD pure-points strategy monitoring & paper execution."""
from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.services.xauusd_live_service import XauusdLiveService

router = APIRouter(prefix='/api/v1/xauusd', tags=['xauusd'])

SizingParam = Literal['lot001', 'lot005', 'lot010', 'fixed05', 'eq25']


def get_xauusd_service(request: Request) -> XauusdLiveService:
    svc = getattr(request.app.state, 'xauusd_live_service', None)
    if svc is None:
        svc = XauusdLiveService()
        request.app.state.xauusd_live_service = svc
    return svc


@router.get('/strategies')
async def list_xauusd_strategies(
    sizing: SizingParam = Query('lot005'),
    period: str = Query('dec_live', max_length=24),
    window_days: int | None = Query(None, ge=3, le=200),
    service: XauusdLiveService = Depends(get_xauusd_service),
):
    try:
        data = await asyncio.to_thread(service.list_strategies, sizing, period, window_days)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {'data': data}


@router.get('/snapshot')
async def get_xauusd_snapshot(
    strategy: str = Query('A_BI_Q60_ATR', max_length=32),
    sizing: SizingParam = Query('lot005'),
    timeframe: Literal['1m', '5m', '15m', '30m', '1h', '4h'] = Query('15m'),
    bars: int = Query(1200, ge=60, le=2500),
    period: str = Query('dec_live', max_length=24),
    window_days: int | None = Query(None, ge=3, le=200),
    focus_ts: int | None = Query(None),
    service: XauusdLiveService = Depends(get_xauusd_service),
):
    try:
        data = await asyncio.to_thread(
            service.get_snapshot, strategy, sizing, timeframe, bars, period, window_days, focus_ts
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {'data': data}


@router.get('/live-tick')
async def get_xauusd_live_tick(
    sizing: SizingParam = Query('lot005'),
    timeframe: Literal['1m', '5m', '15m', '30m', '1h', '4h'] = Query('15m'),
    period: str = Query('dec_live', max_length=24),
    window_days: int | None = Query(None, ge=3, le=200),
    service: XauusdLiveService = Depends(get_xauusd_service),
):
    try:
        data = await asyncio.to_thread(service.get_live_tick, sizing, timeframe, period, window_days)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {'data': data}
