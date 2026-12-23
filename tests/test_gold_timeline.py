"""Offline EC02 replay-to-paper integration with a temporary SQLite ledger."""

import time
from copy import deepcopy
from datetime import datetime, timezone

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routers.xauusd import router
from app.gold.feed import Live02Feed
from app.gold.service import SID, Live02Service
from app.gold.store import SERVER, SYMBOL, bar, connection, initialize, merge
from app.services import xauusd_live_service as base

MIDNIGHT = int(datetime(2026, 12, 15, 16, tzinfo=timezone.utc).timestamp())
NOW = MIDNIGHT + 370  # 00:06:10 Beijing
TIMELINE = "ec02_timeline"


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    db = tmp_path / "quotes.sqlite"
    initialize(db)
    # Include an incompatible Exness prefix in every timeframe. Prices in cents.
    opens = {-7: 200200, 1: 199900, 3: 200300}
    closes = {2: 200200, 5: 200400}
    with connection(db, write=True) as cx:
        for sec in base.PERIODS:
            end = (NOW + 7200) // sec * sec
            rows = []
            for i in range(400, 0, -1):
                wall = end - sec * i
                minute = (wall - 7200 - MIDNIGHT) // 60
                o = opens.get(minute, 200000) if sec == 60 else 200000
                c = closes.get(minute, o) if sec == 60 else o
                if i > 350:
                    o = c = 500000
                values = sec // 60, wall, o, max(o, c) + 10, min(o, c) - 10, c, 30
                rows.append(bar(values, True, "EXNESS_BID" if i > 350 else "MT4"))
            merge(cx, rows)
    (tmp_path / "status.csv").write_text(f"{SERVER},{SYMBOL},2,{NOW},{NOW + 7200}\n")
    return Live02Service(Live02Feed(db, tmp_path))


def _signals(monkeypatch, *rows):
    # The first round trip earns 1.70 before midnight, including replay cost.
    events = np.array(
        [
            (MIDNIGHT + minute * 60, entry, close, int(entry != 0))
            for minute, entry, close in ((-8, 1, 0), (-7, 0, -1), *rows)
        ],
        dtype=np.int64,
    )

    def build(indicators, native, spec, start, end):
        selected = events[(events[:, 0] >= start) & (events[:, 0] < end)]
        return selected, selected[:, 1] != 0

    monkeypatch.setattr(base, "_build_strategy_events", build)


def _ticks(cx, *rows):
    for seq, seconds, bid in rows:
        ts = MIDNIGHT + seconds
        cx.execute(
            "INSERT INTO ticks VALUES(?,?,?,?,?,?,?)",
            (seq, ts, ts + 7200, bid, bid + 8, ts, seq),
        )


def _decision(cx, minute, seq, entry, close, strategy=SID):
    ts = MIDNIGHT + 60 * minute
    cx.execute(
        "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
        (strategy, ts, seq, 1, entry, close, ts + 1),
    )


def _reconcile(snapshot):
    rows, metrics = snapshot["daily"], snapshot["metrics"]
    assert [r["date"] for r in rows] == ["2026-12-16", "2026-12-15"]
    assert (
        sum(r["closed"] for r in rows) == len(snapshot["trades"]) == metrics["trades"]
    )
    assert sum(r["net_points"] for r in rows) == pytest.approx(metrics["net_points"])
    assert sum(r["net_usd"] for r in rows) == pytest.approx(metrics["net_pnl"])
    for row in rows:
        assert row["native_points"] + row["paper_points"] == pytest.approx(
            row["net_points"]
        )
    curve = snapshot["equity_curve"]
    times = [p["time"] for p in curve]
    assert times == sorted(set(times))
    assert curve[-1]["points"] == metrics["net_points"]
    assert curve[-1]["equity"] == rows[0]["end_equity"] == metrics["equity"]
    assert curve[-1]["balance"] == metrics["balance"]


def test_same_day_cutover_uses_each_fill_once_and_keeps_paper_independent(
    service, monkeypatch
):
    # At 00:03 replay would close the long and enter short. Paper goes long.
    _signals(monkeypatch, (0, 1, 0), (1, 0, -1), (2, 1, 0), (3, -1, -1), (4, 0, 1))
    with connection(service._tick_feed.db, write=True) as cx:
        _ticks(
            cx,
            (1, -179, 200000),
            (2, 181, 200900),
            (3, 183, 200000),
            (4, 241, 200000),
            (5, 243, 200100),
            (6, 301, 200100),
            (7, 303, 200100),
            (8, 365, 199900),
        )
        _decision(cx, -3, 1, 1, 0, "retired")
        _decision(cx, 3, 2, 1, 0)
        _decision(cx, 4, 4, 0, -1)
        _decision(cx, 5, 6, -1, 0)

    # Populate both independent caches before requesting the combined view.
    extended = service.get_snapshot(period="full_history")
    assert extended["meta"]["history"]["exness_m1"] > 0
    paper = deepcopy(service.get_snapshot(period="dec_live"))
    snap = service.get_snapshot(period=TIMELINE, timeframe="1m")
    meta = snap["meta"]
    assert meta["period"] == TIMELINE and meta["execution_mode"] == "PAPER_SIMULATION"
    assert meta["paper_start_ts"] == MIDNIGHT + 180
    assert meta["history"]["exness_m1"] == 0
    assert meta["history"]["first_ts"] == snap["candles"][201]["time"]
    assert {c["source"] for c in snap["candles"]} == {"EC02"}
    timeline = meta["timeline"]
    assert (timeline["native_closed"], timeline["native_points"]) == (2, 0.40)
    assert (timeline["paper_closed"], timeline["paper_points"]) == (1, 2.84)
    assert timeline["paper_equity"] == paper["metrics"]["equity"] == 1002.84
    assert timeline["cutoff_count"] == 1
    cutoff = snap["cutoff_position"]
    assert cutoff["entry_ts"] == MIDNIGHT + 120 and cutoff["side"] == "LONG"
    assert cutoff["floating_points"] == 1.70
    (marker,) = [m for m in snap["markers"] if m["time"] == cutoff["entry_ts"]]
    assert marker["origin"] == "ec02_native" and marker["kind"] == "ENTRY"
    assert marker["points"] is None and marker["pnl_usd"] is None
    assert snap["live_execution"]["position"]["entry_ts"] == MIDNIGHT + 303
    trades = snap["trades"]
    assert [(t["origin"], t["points"]) for t in trades] == [
        ("dec_live", 0.92),
        ("ec02_native", -1.30),
        ("ec02_native", 1.70),
    ]
    assert len({t["trade_uid"] for t in trades}) == 3
    assert (trades[0]["entry_ts"], trades[0]["exit_ts"]) == (
        MIDNIGHT + 183,
        MIDNIGHT + 243,
    )
    assert snap["metrics"]["win_rate_pct"] == 66.67
    assert snap["metrics"]["net_points"] == 3.24
    today, prior = snap["daily"]
    assert (prior["origin"], prior["native_points"]) == ("ec02_native", 1.70)
    assert (today["origin"], today["native_points"], today["paper_points"]) == (
        "both",
        -1.30,
        2.84,
    )
    assert (today["opened"], today["closed"], today["cutoff_count"]) == (4, 2, 1)
    _reconcile(snap)
    after = service.get_snapshot(period="dec_live")
    for key in ("metrics", "daily", "trades", "equity_curve", "live_execution"):
        assert after[key] == paper[key]
    assert service.get_snapshot(period="full_history")["trades"] == extended["trades"]

    # A new quote in the current minute changes only the paper mark.
    with connection(service._tick_feed.db, write=True) as cx:
        _ticks(cx, (9, 368, 200150))
    tick = service.get_live_tick(period=TIMELINE)
    cold = Live02Service(service._tick_feed).get_snapshot(period=TIMELINE)
    assert tick["daily"] == cold["daily"][:1]
    assert tick["meta"]["timeline"] == cold["meta"]["timeline"]
    assert tick["position"] == cold["live_execution"]["position"]
    assert tick["metrics"]["net_points"] == cold["metrics"]["net_points"] == 0.74
    assert tick["meta"]["timeline"]["paper_points"] == 0.34
    _reconcile(cold)


def test_first_quiet_decision_moves_cutoff_and_excludes_overnight_float(
    service, monkeypatch
):
    _signals(monkeypatch, (-1, 1, 0), (3, -1, -1))
    with connection(service._tick_feed.db, write=True) as cx:
        _ticks(cx, (1, 181, 200100), (2, 365, 200500))
        _decision(cx, 3, 1, -1, 0, "retired")
    before = service.get_snapshot(period=TIMELINE)
    assert before["meta"]["paper_start_ts"] is None
    timeline = before["meta"]["timeline"]
    assert timeline["paper_points"] == timeline["paper_closed"] == 0
    assert timeline["paper_equity"] == 1000
    assert before["live_execution"]["position"] is None
    assert before["cutoff_position"]["entry_ts"] == MIDNIGHT + 180
    assert before["cutoff_position"]["current_exit_quote"] == 2004.30
    assert before["metrics"]["net_points"] == 4.40
    _reconcile(before)

    # The first persisted decision matters even without a signal or a new tick.
    with connection(service._tick_feed.db, write=True) as cx:
        _decision(cx, 3, 1, 0, 0)
    snap = service.get_snapshot(period=TIMELINE)
    assert snap["cutoff_position"]["entry_ts"] == MIDNIGHT - 60
    assert snap["live_execution"]["position"] is None
    assert snap["metrics"]["trades"] == 1 and snap["metrics"]["net_points"] == 1.70
    assert snap["metrics"]["max_dd_points"] == 0.30
    today, prior = snap["daily"]
    assert (prior["opened"], prior["closed"], prior["cutoff_count"]) == (2, 1, 1)
    assert prior["ending_side"] == "LONG" and today["ending_side"] == "FLAT"
    assert prior["floating_points"] == today["opening_float_points"] == 0
    assert today["opened"] == today["cutoff_count"] == today["net_points"] == 0
    assert all(
        p["points"] == 1.70 for p in snap["equity_curve"] if p["time"] >= MIDNIGHT - 60
    )
    _reconcile(snap)


def test_http_overnight_paper_close_keeps_prior_day_mark(service, monkeypatch):
    _signals(monkeypatch)
    with connection(service._tick_feed.db, write=True) as cx:
        _ticks(
            cx,
            (1, -59, 200000),
            (2, -58, 200000),
            (3, -2, 200200),
            (4, 61, 200100),
            (5, 63, 200100),
        )
        _decision(cx, -1, 1, 1, 0)
        _decision(cx, 1, 4, 0, -1)
    app = FastAPI()
    app.include_router(router)
    app.state.xauusd_live_service = service
    with TestClient(app) as client:
        params = {"period": TIMELINE}
        snap = client.get("/api/v1/xauusd/snapshot", params=params).json()["data"]
        tick = client.get("/api/v1/xauusd/live-tick", params=params).json()["data"]
    assert snap["cutoff_position"] is None
    assert snap["meta"]["timeline"]["cutoff_count"] == 0
    today, prior = snap["daily"]
    assert prior["origin"] == "both" and today["origin"] == "dec_live"
    assert prior["floating_points"] == today["opening_float_points"] == 1.92
    assert prior["paper_points"] == 1.92 and today["paper_points"] == -1
    assert today["closed_points"] == 0.92 and today["ending_side"] == "FLAT"
    assert tick["daily"] == [today]
    assert tick["metrics"]["net_points"] == snap["metrics"]["net_points"] == 2.62
    _reconcile(snap)


def test_timeline_rejects_long_replay_warmup_when_native_h4_is_missing(service):
    with connection(service._tick_feed.db, write=True) as cx:
        cx.execute("UPDATE bars SET origin='EXNESS_BID' WHERE tf=240")
    assert service.get_snapshot(period="full_history")["equity_curve"]
    for view in (service.get_snapshot, service.get_live_tick):
        with pytest.raises(ValueError, match="4h 0/201"):
            view(period=TIMELINE)


def test_no_decisions_stops_on_last_confirmed_day_even_when_offline(
    service, monkeypatch
):
    _signals(monkeypatch, (5, 1, 0))
    monkeypatch.setattr(time, "time", lambda: NOW + 86400)
    snap = service.get_snapshot(period=TIMELINE)
    assert snap["meta"]["paper_decisions"] == 0
    assert snap["equity_curve"][-1]["time"] == MIDNIGHT + 300
    assert snap["cutoff_position"]["entry_ts"] == MIDNIGHT + 300
    assert snap["live_execution"]["position"] is None
    last = snap["daily"][0]
    assert last["date"] == "2026-12-16" and last["origin"] == "ec02_native"
    assert last["cutoff_count"] == last["opened"] == 1
    assert last["net_points"] == last["paper_points"] == last["closed"] == 0
    assert service.get_live_tick(period=TIMELINE)["daily"] == [last]
    _reconcile(snap)
