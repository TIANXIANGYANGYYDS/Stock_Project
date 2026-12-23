"""Read-only HTTP routes for live XAUUSD pure-points strategy monitoring & paper execution."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.gold.bollinger_service import BollingerService
from app.gold.service import Live02Service, SID

log = logging.getLogger(__name__)


class QuoteWorker:
    """Run SQLite reads and the shared simulation cache on one dedicated thread."""

    def __init__(self, service):
        self.service = service
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xauusd")
        self.pending = {}

    async def call(self, method, *args):
        # Access to pending is confined to the ASGI event loop. Polls from multiple
        # tabs can wait for one calculation. A disconnected tab must not cancel it.
        key = (method, *args)
        task = self.pending.get(key)
        if task is None:
            if len(self.pending) >= 8:
                raise HTTPException(
                    503, "黄金行情正在计算，请稍后重试", headers={"Retry-After": "2"}
                )
            task = asyncio.get_running_loop().run_in_executor(
                self.pool, getattr(self.service, method), *args
            )
            self.pending[key] = task

            def release(future):
                self.pending.pop(key, None)
                if not future.cancelled():
                    future.exception()  # A disconnected waiter may never read the result.

            task.add_done_callback(release)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=12)
        except asyncio.TimeoutError as exc:
            log.warning(
                "XAUUSD %s timed out, %d distinct requests pending",
                method,
                len(self.pending),
            )
            raise HTTPException(
                503, "黄金行情响应超时，请稍后重试", headers={"Retry-After": "2"}
            ) from exc

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        for key in ("xauusd_worker", "xauusd_bb_worker"):
            worker = getattr(app.state, key, None)
            if worker is not None:
                worker.close()
                delattr(app.state, key)


router = APIRouter(prefix="/api/v1/xauusd", tags=["xauusd"], lifespan=lifespan)

SizingParam = Literal["lot001"]


async def primary_worker(request: Request) -> QuoteWorker:
    state = request.app.state
    if not hasattr(state, "xauusd_worker"):
        service = getattr(state, "xauusd_live_service", None) or Live02Service()
        state.xauusd_worker = QuoteWorker(service)
    return state.xauusd_worker


async def bollinger_worker(request: Request) -> QuoteWorker:
    state = request.app.state
    if not hasattr(state, "xauusd_bb_worker"):
        service = getattr(state, "xauusd_live_service", None)
        state.xauusd_bb_worker = QuoteWorker(
            BollingerService(service._tick_feed if service else None)
        )
    return state.xauusd_bb_worker


async def get_worker(
    request: Request, strategy: str = Query(SID, max_length=32)
) -> QuoteWorker:
    if strategy == BollingerService.sid:
        return await bollinger_worker(request)
    if strategy != SID:
        raise HTTPException(status_code=404, detail="未知黄金策略")
    return await primary_worker(request)


@router.get("/strategies")
async def list_xauusd_strategies(
    sizing: SizingParam = Query("lot001"),
    period: str = Query("dec_live", max_length=24),
    window_days: int | None = Query(None, ge=3, le=200),
    worker: QuoteWorker = Depends(primary_worker),
    bb: QuoteWorker = Depends(bollinger_worker),
):
    try:
        data, second = await asyncio.gather(
            worker.call("list_strategies", sizing, period, window_days),
            bb.call("list_strategies", sizing, period, window_days),
        )
        data = {**data, "strategies": data["strategies"] + second["strategies"]}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"data": data}


@router.get("/snapshot")
async def get_xauusd_snapshot(
    sizing: SizingParam = Query("lot001"),
    timeframe: Literal["1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"] = Query("15m"),
    bars: int = Query(1200, ge=60, le=2500),
    period: str = Query("dec_live", max_length=24),
    window_days: int | None = Query(None, ge=3, le=200),
    focus_ts: int | None = Query(None),
    worker: QuoteWorker = Depends(get_worker),
):
    try:
        data = await worker.call(
            "get_snapshot",
            worker.service.sid,
            sizing,
            timeframe,
            bars,
            period,
            window_days,
            focus_ts,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"data": data}


@router.get("/live-tick")
async def get_xauusd_live_tick(
    sizing: SizingParam = Query("lot001"),
    timeframe: Literal["1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"] = Query("15m"),
    period: str = Query("dec_live", max_length=24),
    window_days: int | None = Query(None, ge=3, le=200),
    worker: QuoteWorker = Depends(get_worker),
):
    try:
        data = await worker.call(
            "get_live_tick", sizing, timeframe, period, window_days
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"data": data}


@router.get("/ec-status")
async def get_ec_status(worker: QuoteWorker = Depends(get_worker)):
    try:
        return {"data": await worker.call("status")}
    except LookupError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
