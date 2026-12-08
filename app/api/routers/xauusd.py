"""Read-only HTTP routes for live XAUUSD strategy monitoring & paper execution."""
from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.services.xauusd_live_service import XauusdLiveService

router = APIRouter(prefix='/api/v1/xauusd', tags=['xauusd'])


def get_xauusd_service(request: Request) -> XauusdLiveService:
    svc = getattr(request.app.state, 'xauusd_live_service', None)
    if svc is None:
        svc = XauusdLiveService()
        request.app.state.xauusd_live_service = svc
    return svc


@router.get('/strategies')
async def list_xauusd_strategies(
    sizing: Literal['eq25', 'fixed05'] = Query('eq25'),
    window_days: int = Query(14, ge=3, le=60),
    service: XauusdLiveService = Depends(get_xauusd_service),
):
    try:
        data = await asyncio.to_thread(service.list_strategies, sizing, window_days)
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {'data': data}


@router.get('/snapshot')
async def get_xauusd_snapshot(
    strategy: str = Query('H_BI_OPT', max_length=32),
    sizing: Literal['eq25', 'fixed05'] = Query('eq25'),
    timeframe: Literal['1m', '5m', '15m', '30m', '1h', '4h'] = Query('15m'),
    bars: int = Query(240, ge=60, le=600),
    window_days: int = Query(14, ge=3, le=60),
    service: XauusdLiveService = Depends(get_xauusd_service),
):
    try:
        data = await asyncio.to_thread(service.get_snapshot, strategy, sizing, timeframe, bars, window_days)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {'data': data}
