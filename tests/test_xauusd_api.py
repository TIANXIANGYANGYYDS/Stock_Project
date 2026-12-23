"""Deterministic XAUUSD tests. No broker, database server or legacy tape required."""

import json
from datetime import datetime, timezone

import numpy as np
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routers.xauusd import router
from app.gold.archive import archive
from app.gold.feed import Live02Feed
from app.gold.service import Live02Service, SID
from app.gold.store import bar, connection, coverage, initialize, merge
from app.services import xauusd_live_service as base


@pytest.fixture
def service(tmp_path):
    db = tmp_path / "quotes.sqlite"
    initialize(db)
    end = int(datetime(2026, 12, 8, 12, tzinfo=timezone.utc).timestamp())
    with connection(db, write=True) as cx:
        for tf in (1, 5, 15, 30, 60, 240, 1440):
            boundary = end // (60 * tf) * (60 * tf) + 7200
            rows = []
            for i in range(600, 0, -1):
                origin = "EXNESS_BID" if tf <= 60 and i > 350 else "MT4"
                wall = boundary - 60 * tf * i
                rows.append(
                    bar((tf, wall, 350000, 350900, 349200, 350100, 37), True, origin)
                )
            merge(cx, rows)
    return Live02Service(Live02Feed(db, tmp_path))


def test_coverage_native_priority_and_archive(service, tmp_path):
    db = service._tick_feed.db
    with connection(db, write=True) as cx:
        wall = cx.execute("SELECT min(wall) FROM bars WHERE tf=1").fetchone()[0]
        old = bar((1, wall, 350000, 350900, 349200, 350100, 37), True, "EXNESS_BID")
        new = bar((1, wall, 350002, 350900, 349200, 350101, 38), True, "MT4")
        assert merge(cx, [new]) == 1
        assert merge(cx, [old]) == 0
        assert (
            merge(
                cx,
                [
                    bar(
                        (1, wall + 601 * 60, 350000, 350900, 349200, 350100, 37),
                        False,
                        "HST401",
                    )
                ],
            )
            == 1
        )
    m = coverage(db)["bars"]["1"]
    assert (m["confirmed"], m["ec_confirmed"], m["exness_confirmed"]) == (600, 351, 249)
    out = tmp_path / "parquet"
    a = archive(db, out)
    table = pq.read_table(out / "bars-1.parquet")
    assert a["files"]["bars-1.parquet"]["rows"] == 600
    assert table.column("origin").to_pylist().count("EXNESS_BID") == 249
    assert table.column("c")[0].as_py() == 350101
    assert table.column("confirmed").to_pylist() == [1] * 600


def test_historical_bid_and_live_quotes_have_separate_fills():
    prices = np.array(
        [[350000, 350100, 349900, 350000], [350100, 350200, 350100, 350100]]
    )
    args = (
        np.array([120, 180]),
        prices,
        np.full((2, 8), 300),
        np.array([[120, 1, 0, 1], [180, 0, -1, 0]]),
        np.array([0, 1]),
        np.array([True, False]),
        base.STRATEGY_META[SID]["spec"],
    )
    for qty in [1, 5, 10]:
        run = base._run_pure_points_paper_engine(*args, qty_oz=qty, bid_ask_only=False)
        trade = run["trades"][0]
        assert (
            trade["entry_price"],
            trade["exit_price"],
            trade["points"],
            trade["pnl_usd"],
        ) == (3500.30, 3501, 0.7, 0.7 * qty)
    ticks = {120: [(125000, 350000, 350011)], 180: [(183000, 350100, 350120)]}
    with pytest.raises(ValueError):
        base._run_pure_points_paper_engine(
            *args, qty_oz=5, bid_ask_only=False, minute_ticks=ticks
        )
    live = base._run_pure_points_paper_engine(*args, qty_oz=5, minute_ticks=ticks)
    assert live["trades"][0]["entry_ts"] == 125
    assert live["trades"][0]["points"] == 0.89
    blocked = base._run_pure_points_paper_engine(*args, qty_oz=200, bid_ask_only=False)
    assert not blocked["trades"]
    assert blocked["metrics"]["margin_skips"] == 1


def test_http_replay_focus_labels_and_compatibility(service):
    app = FastAPI()
    app.include_router(router)
    app.state.xauusd_live_service = service
    api = "/api/v1/xauusd/"
    with TestClient(app) as client:
        assert client.get(api + "snapshot?strategy=UNKNOWN_STRAT").status_code == 404
        assert client.get(api + "snapshot?strategy=A_BI_Q60_ATR").status_code == 404
        assert client.get(api + "snapshot?sizing=lot005").status_code == 422
        assert client.get(api + "snapshot?period=custom").status_code == 422
        live = client.get(api + "snapshot").json()["data"]
        assert SID == "W351582"
        assert live["strategy"]["sizing"] == "lot001"
        assert not live["meta"]["live_trading_enabled"]
        assert live["meta"]["paper_start_ts"] is None
        assert live["meta"]["paper_decisions"] == 0
        assert live["daily"][0]["net_points"] == 0
        assert live["daily"][0]["ending_side"] == "FLAT"
        assert (
            live["strategy"]["id"] == SID
            and live["meta"]["execution_mode"] == "PAPER_SIMULATION"
        )
        assert live["trades"] == [] and live["equity_curve"] == []
        assert live["quote"]["ask"] is None and live["quote"]["mid"] is None
        start = client.get(api + "ec-status").json()["data"]["bars"]["1"][
            "first_ec_utc"
        ]
        replay = client.get(
            api + "snapshot",
            params={
                "period": "full_history",
                "timeframe": "1m",
                "focus_ts": start,
                "bars": 60,
            },
        ).json()["data"]
        assert len(replay["signal_matrix"]) == 6
        assert replay["meta"]["execution_mode"] == "BAR_REPLAY"
        assert replay["meta"]["history"]["assumed_spread"] == 0.30
        assert replay["candles"][19]["source"] == "EXNESS_BID"
        assert replay["candles"][20]["source"] == "EC02"
        assert replay["equity_curve"]
        assert replay["quote"]["ask"] is None and replay["quote"]["spread"] is None
        assert replay["signal_proximity"] is None
        live_tick = client.get(api + "live-tick?period=full_history").json()["data"]
        assert live_tick["meta"]["ec02"]["execution"] == "observed_bid_ask"
        assert live_tick["quote"]["ask"] is None
        assert live_tick["daily"] == live["daily"][:1]
        assert live_tick["meta"]["live_trading_enabled"] is False
        assert live_tick["meta"]["paper_decisions"] == 0
        assert client.post(api + "snapshot").status_code == 405
        available = client.get(api + "strategies").json()["data"]["strategies"]
        assert [x["id"] for x in available] == [SID, "BBM5_V1"]
        assert live_tick["meta"]["strategy_id"] == SID
        assert client.get(api + "live-tick?strategy=bad").status_code == 404
        params = {"period": "ec02_timeline", "strategy": "BBM5_V1"}
        bb = client.get(api + "snapshot", params=params).json()["data"]
        tick = client.get(api + "live-tick", params=params).json()["data"]
        assert bb["meta"]["strategy_id"] == tick["meta"]["strategy_id"] == "BBM5_V1"
        assert bb["timeframe"] == "5m" and not bb["signal_matrix"]
        assert bb["bollinger"] == tick["bollinger"]
        assert bb["bollinger"]["signal"] == "FLAT"
        assert bb["candles"][-1]["bb_middle"] == 3501
        assert all(c["source"] == "EC02" for c in bb["candles"])
        assert bb["meta"]["timeline"]["native_closed"] == 0
        assert bb["meta"]["history"]["exness_m1"] == 0
        assert not bb["meta"]["live_trading_enabled"]
        assert "bollinger" not in client.get(api + "snapshot").json()["data"]
        assert (
            client.get(api + "ec-status", params=params).json()["data"]["strategy_id"]
            == "BBM5_V1"
        )
        json.dumps(replay, allow_nan=False)


def test_all_trades_and_early_markers_are_returned(service, monkeypatch):
    def events(indicators, native, spec, start, end):
        t = indicators[60]["start"][2:]
        n = len(t)
        side = np.where(np.arange(n) % 2 == 0, 1, -1)
        return np.column_stack([t, side, side, np.ones(n, dtype=np.int64)]), np.ones(
            n, dtype=bool
        )

    monkeypatch.setattr(base, "_build_strategy_events", events)
    s = service.get_snapshot(period="full_history", sizing="lot001", timeframe="1m")
    assert len(s["trades"]) == s["metrics"]["trades"] > 250
    t = s["trades"][-1]
    f = service.get_snapshot(
        period="full_history",
        sizing="lot001",
        bars=60,
        timeframe="1m",
        focus_ts=t["entry_ts"],
    )
    assert any(m["trade_uid"] == t["trade_uid"] for m in f["markers"])


def test_quote_worker_coalesces_polls_and_limits_backlog():
    import asyncio
    import threading
    from fastapi import HTTPException
    from app.api.routers.xauusd import QuoteWorker

    async def scenario():
        done = threading.Event()
        calls = []
        threads = set()

        class Service:
            def read(self, key):
                calls.append(key)
                threads.add(threading.get_ident())
                assert done.wait(3)
                return key

        worker = QuoteWorker(Service())
        try:
            group = [asyncio.create_task(worker.call("read", 0)) for _ in range(60)]
            others = [asyncio.create_task(worker.call("read", i)) for i in range(1, 8)]
            await asyncio.sleep(0)
            assert len(worker.pending) == 8
            group[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await group[0]
            with pytest.raises(HTTPException) as exc:
                await worker.call("read", 8)
            assert exc.value.status_code == 503
            done.set()
            assert await asyncio.gather(*group[1:]) == [0] * 59
            assert await asyncio.gather(*others) == list(range(1, 8))
            assert not worker.pending
            assert calls == list(range(8))
            assert await worker.call("read", 0) == 0
            assert len(threads) == 1 and threading.get_ident() not in threads
        finally:
            done.set()
            worker.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("side", [-1, 1])
@pytest.mark.parametrize("qty", [1, 5, 10])
def test_flat_round_trip_includes_spread_and_slippage_once(side, qty):
    run = base._run_pure_points_paper_engine(
        np.array([120, 180]),
        np.full((2, 4), 350000),
        np.full((2, 8), 300),
        np.array([[120, side, 0, 1], [180, 0, -side, 0]]),
        np.array([0, 1]),
        np.array([True, False]),
        base.STRATEGY_META[SID]["spec"],
        qty_oz=qty,
        bid_ask_only=False,
    )
    assert run["trades"][0]["points"] == run["metrics"]["net_points"] == -0.30
    assert run["trades"][0]["pnl_usd"] == -0.30 * qty
    assert run["points_curve"].tolist() == [-30, -30]


def test_native_has_independent_indicator_history_and_no_exness_tail(service):
    db = service._tick_feed.db
    before = service.get_snapshot(period="ec02_native", timeframe="1m")
    h = before["meta"]["history"]
    assert h["validation_ready"] and h["exness_m1"] == 0
    assert h["round_trip_cost_points"] == 0.30
    assert all(c["source"] == "EC02" for c in before["candles"])
    assert h["first_ts"] == before["candles"][201]["time"]
    with connection(db, write=True) as cx:
        cx.execute(
            "UPDATE bars SET o=10000,h=12000,l=9000,c=11000 WHERE origin='EXNESS_BID'"
        )
        wall = cx.execute("SELECT max(wall) FROM bars WHERE tf=1").fetchone()[0]
        merge(
            cx,
            [
                bar(
                    (1, wall + 60, 450000, 450100, 450000, 450100, 12),
                    True,
                    "EXNESS_BID",
                )
            ],
        )
    extended = service.get_snapshot(period="full_history", timeframe="1m")
    assert extended["meta"]["history"]["last_ts"] == h["last_ts"] + 60
    assert extended["candles"][-1]["source"] == "EXNESS_BID"
    after = service.get_snapshot(period="ec02_native", timeframe="1m")
    assert h == after["meta"]["history"]
    for key in ("quote", "candles", "metrics", "trades", "signal_matrix"):
        assert before[key] == after[key]
    assert service.get_snapshot(period="ec02_native", timeframe="3m")["candles"]
    assert service.get_snapshot(period="ec02_native", timeframe="1d")["candles"]


def test_missing_native_hour_is_not_replaced_by_exness(service):
    with connection(service._tick_feed.db, write=True) as cx:
        cx.execute("UPDATE bars SET origin='EXNESS_BID' WHERE tf=60")
    extended = service.get_snapshot(period="full_history")
    assert not extended["meta"]["history"]["validation_ready"]
    with pytest.raises(ValueError, match="1h 0/201"):
        service.get_snapshot(period="ec02_native")
    assert not service.get_snapshot(period="dec_live")["meta"]["ec02"]["signal_ready"]
