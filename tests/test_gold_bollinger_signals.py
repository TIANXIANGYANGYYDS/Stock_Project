"""Offline monitor checks against a disposable ledger and synthetic decisions."""

import json
import sqlite3
import time

import numpy as np
import pytest

from app.gold import signals
from app.gold.bollinger_service import BollingerService
from app.gold.feed import Live02Feed
from app.gold.store import SERVER, SYMBOL, bar, connection, initialize, merge


BB = "BBM5_V1"
MINUTE = 1797026400
NOW = MINUTE + 8
PLAN = dict(side=1, stop=199900, target=200170, pattern="多头吞没")


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    db = tmp_path / "quotes.sqlite"
    initialize(db)
    with connection(db, write=True) as cx:
        # Only the native M1 and M5 series are available. No H1 or Q warmup.
        ohlcv = (200000, 200010, 199990, 200000, 9)
        for tf in (1, 5):
            merge(
                cx,
                [
                    bar((tf, MINUTE + 7200 - i * tf * 60, *ohlcv), True, "MT4")
                    for i in range(24, 0, -1)
                ],
            )
        cx.execute(
            "INSERT INTO ticks VALUES(?,?,?,?,?,?,?)",
            (1, NOW, NOW + 7200, 200000, 200008, NOW, 1),
        )
    (tmp_path / "status.csv").write_text(f"{SERVER},{SYMBOL},2,{NOW},{NOW + 7200}\n")
    svc = BollingerService(Live02Feed(db, tmp_path))
    plans = svc._get_indicators()[-1]["plans"]
    plans[MINUTE] = PLAN.copy()
    return svc, plans


def test_decision_and_plan_are_sealed_once_independently_of_q(monitor, monkeypatch):
    svc, plans = monitor
    db = svc._tick_feed.db
    with connection(db, write=True) as cx:
        cx.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
            (signals.SID, MINUTE, 1, 0, -1, 1, NOW),
        )
        cx.execute("INSERT INTO paper_risk VALUES(?,?,?)", (signals.SID, MINUTE, 10))
    plans[MINUTE]["stop"] = np.int64(199900)
    first = signals.evaluate(svc)
    assert first == dict(
        state="READY", minute=MINUTE, entry=1, exit_signal=0, evaluated=NOW
    )

    # Restart and a changed signal in the same minute cannot rewrite the plan.
    initialize(db)
    monkeypatch.setattr(time, "time", lambda: NOW + 3)
    plans[MINUTE] = dict(side=-1, stop=200100, target=199850, pattern="空头反转")
    assert signals.evaluate(svc) == first
    with connection(db) as cx:
        assert cx.execute("SELECT * FROM bollinger_plans").fetchall() == [
            (BB, MINUTE, 1, 199900, 200170, PLAN["pattern"])
        ]
        assert cx.execute(
            "SELECT strategy,entry FROM decisions ORDER BY strategy"
        ).fetchall() == [(BB, 1), (signals.SID, -1)]
        assert cx.execute("SELECT * FROM paper_risk").fetchall() == [
            (signals.SID, MINUTE, 10)
        ]


def test_quiet_minute_stays_flat_even_if_corrected_later(monitor):
    svc, plans = monitor
    plans[MINUTE - 300] = plans.pop(MINUTE)
    quiet = signals.evaluate(svc)
    assert quiet["state"] == "READY" and quiet["entry"] == quiet["exit_signal"] == 0
    plans[MINUTE] = PLAN
    assert signals.evaluate(svc) == quiet
    with connection(svc._tick_feed.db) as cx:
        assert not cx.execute("SELECT 1 FROM bollinger_plans").fetchone()
        assert not cx.execute("SELECT 1 FROM paper_risk").fetchone()


def test_preconditions_and_commit_time_read_only_check(monitor, monkeypatch):
    svc, _ = monitor
    svc._validation_start = None
    assert signals.evaluate(svc)["state"] == "WAIT_HISTORY"
    svc._validation_start = MINUTE
    svc._changed = [300]
    assert signals.evaluate(svc)["state"] == "HISTORY_CHANGED"
    svc._changed = []
    states = iter((3, 2, 3))
    monkeypatch.setattr(signals, "heartbeat", lambda folder: next(states))
    assert signals.evaluate(svc)["state"] == "READ_ONLY_REQUIRED"
    assert signals.evaluate(svc)["state"] == "STALE"
    assert svc._tick_feed.paper_info(BB) == (None, None, 0)


def test_plan_and_decision_roll_back_together(monitor):
    svc, plans = monitor
    plans[MINUTE]["pattern"] = None
    with pytest.raises(sqlite3.IntegrityError):
        signals.evaluate(svc)
    assert svc._tick_feed.paper_info(BB) == (None, None, 0)


def test_bollinger_publishes_separate_monitor_and_paper_files(
    monitor, tmp_path, monkeypatch
):
    from app.gold import bollinger_service

    svc, _ = monitor
    monkeypatch.setattr(bollinger_service, "BollingerService", lambda feed: svc)
    monkeypatch.setattr(signals, "ROOT", tmp_path)
    monkeypatch.setattr(signals, "initialize", lambda: initialize(svc._tick_feed.db))
    monkeypatch.setattr(signals.os, "umask", lambda mask: None)

    def finish_one_poll(delay):
        assert delay == 0.45
        raise SystemExit

    monkeypatch.setattr(time, "sleep", finish_one_poll)
    with pytest.raises(SystemExit):
        signals.run(bollinger=True)
    event = json.loads((tmp_path / "monitor_bb.json").read_text())
    paper = json.loads((tmp_path / "paper_bb.json").read_text())
    assert event["strategy"] == paper["strategy"] == BB
    assert event["entry"] == paper["decisions"] == 1
    assert paper["positions"] == {"lot001": None} and paper["paper_only"]
    assert not (tmp_path / "monitor.json").exists()
    assert not (tmp_path / "paper.json").exists()
    assert not list(tmp_path.glob("*.part"))


def test_cold_service_uses_frozen_plan_only_after_a_later_second(monitor, monkeypatch):
    svc, plans = monitor
    assert signals.evaluate(svc)["entry"] == 1
    plans.clear()
    feed = svc._tick_feed
    with connection(feed.db, write=True) as cx:
        for seq, ts, bid in [
            (2, NOW, 199930),
            (3, NOW + 1, 200000),
            (4, NOW + 2, 200200),
        ]:
            cx.execute(
                "INSERT INTO ticks VALUES(?,?,?,?,?,?,?)",
                (seq, ts, ts + 7200, bid, bid + 8, ts, seq),
            )
    monkeypatch.setattr(time, "time", lambda: NOW + 2)
    cold = BollingerService(feed)
    run = cold._compute_bundle()["runs"][BB, "lot001"]
    (trade,) = run["trades"]
    assert (trade["entry_ts"], trade["exit_ts"]) == (NOW + 1, NOW + 2)
    assert (trade["entry_price"], trade["exit_price"]) == (2000.08, 2002)
    assert trade["target_price"] == 2001.70 and trade["pattern"] == PLAN["pattern"]
