"""No connection to any broker. All example prices are confined to pytest tmp_path."""

import hashlib
import json
import time
from datetime import datetime, timezone

import numpy as np
import pyarrow.parquet as pq
import pytest

from app.gold.archive import archive
from app.gold.feed import Live02Feed
from app.gold.service import Live02Service
from app.gold.signals import evaluate
from app.gold.store import (
    SERVER,
    SYMBOL,
    bar,
    connection,
    coverage,
    import_history,
    ingest_file,
    initialize,
    merge,
    parse_line,
    utc,
)
from app.services import xauusd_live_service as base


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "test.sqlite"
    initialize(path)
    return path


def test_wall_clock_retained():
    for month, hours in ((7, 3), (12, 2)):
        wall = int(datetime(2026, month, 2, 12, tzinfo=timezone.utc).timestamp())
        assert utc(wall) == wall - 3600 * hours


def test_import_native_overrides_closed_export(tmp_path, db):
    path = tmp_path / "sample.csv"
    path.write_text(
        "tf,wall,open,high,low,close,volume\n1,1704067200,10.00,11.00,9.00,11.00,3\n1,1704067260,10.00,11.00,9.00,10.00,8\n"
    )
    with pytest.raises(ValueError):
        import_history(path, "wrong", db)
    sig = hashlib.sha256(path.read_bytes()).hexdigest()
    assert import_history(path, sig, db) == 2
    assert import_history(path, sig, db) == 0
    assert coverage(db)["bars"]["1"]["confirmed"] == 2
    row = bar((1, 1704067260, 10, 12, 9, 12, 10), True, "MT4")
    with connection(db, write=True) as cx:
        assert merge(cx, [row]) == 1
        assert merge(cx, [row]) == 0
    assert coverage(db)["bars"]["1"]["confirmed"] == 2


@pytest.mark.parametrize(
    "prefix",
    [
        "ECMarketsLtd-Live11,XAUUSD",
        "ECMarkets-Demo,XAUUSD",
        "ECMarkets-Live02,EURUSD",
        "DBGMarkets-Live2,XAUUSD",
    ],
)
def test_foreign_feeds_rejected(prefix):
    with pytest.raises(ValueError):
        parse_line((prefix + ",1704067200,100,105,1704060000,17").encode(), "T")


def test_atomic_tail_and_parquet(db, tmp_path):
    f = tmp_path / "T-19999.csv"
    line = f"{SERVER},{SYMBOL},1704067200,100,105,1704060000,17\r\n".encode()
    f.write_bytes(line * 2 + line[:6])
    assert ingest_file(f, db) == 2
    assert ingest_file(f, db) == 0
    with f.open("ab") as out:
        out.write(line[6:])
    assert ingest_file(f, db) == 1
    out = tmp_path / "archive"
    manifest = archive(db, out)
    assert manifest == archive(db, out)
    name = next(k for k in manifest["files"] if k.startswith("ticks-"))
    assert pq.read_table(out / name).column("seq").to_pylist() == [1, 2, 3]
    with f.open("ab") as more:
        more.write(line + b"wrong,source\n")
    with pytest.raises(ValueError):
        ingest_file(f, db)
    assert coverage(db)["tick_count"] == 3


def populate(db, folder, h1=True):
    # Deterministic boundary to avoid sleeping across a minute rollover.
    now = 1797026425
    minute = now // 60 * 60
    with connection(db, write=True) as cx:
        for tf in (1, 5, 15, 30, 60, 240, 1440):
            sec = tf * 60
            end = minute // sec * sec
            merge(
                cx,
                [
                    bar(
                        (tf, end + 7200 - i * sec, 200000, 200015, 199975, 200005, 30),
                        True,
                        "EXNESS_BID" if tf == 60 and not h1 else "MT4",
                    )
                    for i in range(450, 0, -1)
                ],
            )
    (folder / "status.csv").write_text(f"{SERVER},{SYMBOL},2,{now},{now + 7200}\n")
    return now


@pytest.mark.parametrize("native", [True, False])
def test_no_synthetic_quotes_and_freshness(db, tmp_path, monkeypatch, native):
    now = populate(db, tmp_path, native)
    monkeypatch.setattr(time, "time", lambda: now)
    svc = Live02Service(Live02Feed(db, tmp_path))
    res = svc.get_snapshot(bars=80)
    json.dumps(res, allow_nan=False)
    assert res["meta"]["ec02"]["native_h1"] == native
    assert res["quote"]["mid"] is None and res["quote"]["ask"] is None
    assert res["quote"]["spread"] is None and res["strategy"]["benchmark_18m"] is None
    assert res["trades"] == [] and res["signal_proximity"] is None
    assert evaluate(svc)["state"] == "WAIT_QUOTES"
    f = tmp_path / "T-20798.csv"
    f.write_text(f"{SERVER},{SYMBOL},{now + 7200},200099,200141,{now},124\n")
    ingest_file(f, db)
    tick = svc.get_live_tick(timeframe="1m")
    assert not tick["meta"]["ec02"]["signal_ready"]
    assert tick["quote"]["ask"] == 2001.41
    assert tick["quote"]["spread"] == 0.42
    assert tick["forming_candle"]["close"] == 2000.99
    for _ in range(2):
        assert evaluate(svc)["state"] == ("READY" if native else "WAIT_H1")
    with connection(db) as cx:
        assert cx.execute("select count(*) from decisions").fetchone()[0] == int(native)
    monkeypatch.setattr(time, "time", lambda: now + 24)
    assert not svc.get_live_tick()["meta"]["ec02"]["signal_ready"]
    assert svc.get_live_tick()["quote"]["ask"] is None


@pytest.mark.parametrize("side", [1, -1])
def test_real_fill_prices_and_seconds(side):
    spec = base.STRATEGY_META[base.PRIMARY_STRATEGY_ID]["spec"]
    t = np.array([120])
    ticks = {
        120: [
            (121000, 200000, 200045),
            (138000, 200000 - 800 * side, 200045 - 800 * side),
        ]
    }
    args = (
        t,
        np.zeros((1, 4)),
        np.array([[200] * 12]),
        np.array([[120, side, 0, 1]]),
        np.array([0]),
        np.array([True]),
        spec,
    )
    run = base._run_pure_points_paper_engine(
        *args, qty_oz=1, minute_ticks=ticks, bid_ask_only=True
    )
    trade = run["trades"][0]
    assert trade["entry_price"] == (2000.45 if side == 1 else 2000)
    assert trade["points"] == -8.45
    assert trade["entry_ts"] == 121 and trade["exit_ts"] == 138
    with pytest.raises(ValueError):
        base._run_pure_points_paper_engine(
            *args, qty_oz=1, minute_ticks={}, bid_ask_only=True
        )


def test_incremental_replay_preserves_stops_and_fill_times():
    spec = base.STRATEGY_META[base.PRIMARY_STRATEGY_ID]["spec"]
    ticks = {
        120: [(124000, 200000, 200045)],
        180: [(182000, 201650, 201690)],
        240: [(241000, 202180, 202220), (247000, 201480, 201550)],
    }
    state = {}

    def simulate(n, window, checkpoint):
        return base._run_pure_points_paper_engine(
            np.arange(120, 120 + 60 * n, 60),
            np.zeros((n, 4)),
            np.full((n, 12), 200),
            np.array([[120, 1, 0, 1]]),
            np.array([0]),
            np.array([True]),
            spec,
            qty_oz=5,
            minute_ticks=window,
            bid_ask_only=True,
            checkpoint=checkpoint,
        )

    first = simulate(2, {k: v for k, v in ticks.items() if k <= 180}, state)
    assert first["position"]["locked_points"] == 2
    for _ in range(2):
        resumed = simulate(3, {k: v for k, v in ticks.items() if k >= 180}, state)
        baseline = simulate(3, ticks, None)
        assert resumed["metrics"] == baseline["metrics"]
        assert resumed["trades"] == baseline["trades"]
        assert resumed["trades"][0]["entry_ts"] == 124
        assert resumed["trades"][0]["exit_ts"] == 247
        np.testing.assert_array_equal(resumed["curve"], baseline["curve"])


def test_stale_ticks_do_not_move_closed_prices(db, tmp_path, monkeypatch):
    now = populate(db, tmp_path)
    monkeypatch.setattr(time, "time", lambda: now)
    f = tmp_path / "T-20798.csv"
    f.write_text(f"{SERVER},{SYMBOL},{now + 7200},200077,200123,{now - 100},100\n")
    ingest_file(f, db)
    svc = Live02Service(Live02Feed(db, tmp_path))
    snapshot = svc.get_snapshot(timeframe="1m", bars=60)
    assert snapshot["meta"]["ec02"]["state"] == "STALE"
    assert snapshot["candles"][-1]["close"] == snapshot["quote"]["bid"] == 2000.05
    assert not snapshot["trades"]
    assert not svc._tick_feed.paper_events(base.PRIMARY_STRATEGY_ID, now - 200, now)[0]


def test_in_progress_minute_replay_matches_cold_start(db, tmp_path, monkeypatch):
    now = populate(db, tmp_path)
    feed = Live02Feed(db, tmp_path)
    svc = Live02Service(feed)
    f = tmp_path / "T-20798.csv"
    minute = now // 60 * 60
    current = now
    monkeypatch.setattr(time, "time", lambda: current)
    for i in range(6):
        current = now + i * 26
        (tmp_path / "status.csv").write_text(
            f"{SERVER},{SYMBOL},2,{current},{current + 7200}\n"
        )
        if current // 60 * 60 > minute:
            with connection(db, write=True) as cx:
                merge(
                    cx,
                    [
                        bar(
                            (1, minute + 7200, 200005, 200200, 200000, 200090, 22),
                            True,
                            "MT4",
                        )
                    ],
                )
            minute = current // 60 * 60
        with f.open("a") as stream:
            stream.write(
                f"{SERVER},{SYMBOL},{current + 7200},{200099 + i},{200141 + i},{current},{124 + i}\n"
            )
        ingest_file(f, db)
        evaluate(svc)
        a = svc.get_snapshot(timeframe="1m", bars=60)
        b = Live02Service(feed).get_snapshot(timeframe="1m", bars=60)
        for field in ("quote", "equity_curve", "trades", "live_execution", "metrics"):
            assert a[field] == b[field]
        assert a["quote"]["is_live_tick"]
    assert len(a["equity_curve"]) >= 3


def test_m5_boundary_waits_for_native_close(db, tmp_path, monkeypatch):
    now = populate(db, tmp_path)
    # Start with all minute bars present but the just-completed M5 still in transit.
    minute = now // 60 * 60
    assert minute % 300 == 0
    monkeypatch.setattr(time, "time", lambda: now)
    with connection(db, write=True) as cx:
        m5 = cx.execute(
            "SELECT * FROM bars WHERE tf=5 ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        assert m5[2] + 300 == minute
        cx.execute("DELETE FROM bars WHERE tf=5 AND wall=?", (m5[1],))
    f = tmp_path / "T-20798.csv"
    f.write_text(f"{SERVER},{SYMBOL},{now + 7200},200099,200141,{now},124\n")
    ingest_file(f, db)
    svc = Live02Service(Live02Feed(db, tmp_path))
    assert evaluate(svc)["state"] == "WAIT_HISTORY"
    with connection(db, write=True) as cx:
        assert not cx.execute("SELECT 1 FROM decisions").fetchone()
        assert merge(cx, [m5]) == 1
    assert evaluate(svc)["state"] == "READY"
    assert evaluate(svc)["state"] == "READY"
    with connection(db) as cx:
        assert cx.execute("SELECT count(*) FROM decisions").fetchone() == (1,)


def test_native_three_minute_bars_are_complete_and_corrected(db):
    t = 1704067200

    def m1(i, price=100):
        return bar((1, t + 60 * i, 100, price, 90, price, i + 1), True, "MT4")

    with connection(db, write=True) as cx:
        merge(cx, [m1(0), m1(2)])
        assert cx.execute("select count(*) from bars where tf=3").fetchone() == (0,)
        merge(cx, [m1(1, 130)])
        assert cx.execute(
            "select o,h,l,c,volume,origin from bars where tf=3"
        ).fetchone() == (100, 130, 90, 100, 6, "EC02_M1")
        merge(cx, [m1(2, 150)])
        assert cx.execute("select h,c from bars where tf=3").fetchone() == (150, 150)
        with pytest.raises(ValueError, match="Unsupported"):
            merge(cx, [bar((1, t, 100, 100, 90, 100, 1), True, "LIVE11")])


def test_live_decision_cannot_fill_on_an_earlier_tick(db, tmp_path, monkeypatch):
    now = populate(db, tmp_path)
    minute = now // 60 * 60
    monkeypatch.setattr(time, "time", lambda: now)
    with connection(db, write=True) as cx:
        for seq, bid in enumerate((190000, 200801, 200901, 200001, 200200), 1):
            ts = minute + seq
            cx.execute(
                "INSERT INTO ticks VALUES(?,?,?,?,?,?,?)",
                (seq, ts, ts + 7200, bid, bid + 8, ts, seq),
            )
        cx.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
            (base.PRIMARY_STRATEGY_ID, minute, 2, 1, 1, 0, minute + 3),
        )
    svc = Live02Service(Live02Feed(db, tmp_path))
    pos = svc.get_snapshot()["live_execution"]["position"]
    assert pos["entry_price"] == 2000.09 and pos["entry_ts"] == minute + 4
    assert pos["floating_points"] == 1.91 and pos["mfe_usd"] == 1.91


def test_live_ingress_rejects_unclosed_minute(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1704060001)
    with pytest.raises(ValueError, match="closed"):
        parse_line(f"{SERVER},{SYMBOL},1,1704067200,100,120,90,101,35".encode(), "B")


def test_refuse_to_relabel_a_legacy_quote_database(tmp_path):
    import sqlite3

    db = tmp_path / "old.sqlite"
    with sqlite3.connect(db) as cx:
        cx.execute("CREATE TABLE ticks(ts INTEGER)")
    with pytest.raises(sqlite3.DatabaseError):
        initialize(db)


def test_no_exness_forming_bar_offline(db, tmp_path):
    populate(db, tmp_path)
    with connection(db, write=True) as cx:
        cx.execute("UPDATE bars SET origin='EXNESS_BID'")
    svc = Live02Service(Live02Feed(db, tmp_path))
    s = svc.get_snapshot(timeframe="15m")
    assert all(
        c["source"] == "EXNESS_BID" and not c["is_forming"] for c in s["candles"]
    )
    assert not s["meta"]["ec02"]["signal_ready"]
    assert not svc.get_live_tick()["forming_candle"]


def test_paper_never_inherits_other_strategy_or_fills_after_minute(
    db, tmp_path, monkeypatch
):
    now = populate(db, tmp_path)
    m = now // 60 * 60
    monkeypatch.setattr(time, "time", lambda: now)
    feed = Live02Feed(db, tmp_path)
    svc = Live02Service(feed)
    with connection(db, write=True) as cx:
        for i, ts in enumerate((m - 59, m - 1, m + 1, m + 2), 1):
            cx.execute(
                "INSERT INTO ticks VALUES(?,?,?,?,?,?,?)",
                (i, ts, ts + 7200, 200000, 200008, ts, i),
            )
        cx.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
            ("retired-strategy", m - 60, 1, 1, 1, 0, m - 59),
        )
    empty = svc.get_snapshot()
    assert empty["meta"]["paper_start_ts"] is None
    assert empty["live_execution"]["position"] is None
    assert empty["equity_curve"] == []
    sid = base.PRIMARY_STRATEGY_ID
    with connection(db, write=True) as cx:
        cx.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
            (sid, m - 60, 2, 1, -1, 0, m - 1),
        )
    # Last tick was at evaluation, next tick in the next minute must not fill it.
    passed = svc.get_snapshot()
    assert passed["meta"]["paper_start_ts"] == m - 60
    assert passed["meta"]["paper_decisions"] == 1
    assert passed["live_execution"]["position"] is None
    assert not passed["trades"]
    assert not passed["daily"][0]["opened"]
    with connection(db, write=True) as cx:
        cx.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)", (sid, m, 3, 1, 1, 0, m + 1)
        )
    filled = svc.get_snapshot()
    assert filled["daily"][0]["opened"] == 1
    assert filled["daily"][0]["net_points"] == -0.08
    assert filled["live_execution"]["position"]["entry_ts"] == m + 2
    assert svc.get_live_tick()["daily"] == filled["daily"][:1]
    assert Live02Service(feed).get_snapshot()["daily"] == filled["daily"]


def test_h4_required_and_broker_clock_alignment(db, tmp_path, monkeypatch):
    now = populate(db, tmp_path)
    monkeypatch.setattr(time, "time", lambda: now)
    feed = Live02Feed(db, tmp_path)
    with connection(db, write=True) as cx:
        cx.execute("UPDATE bars SET origin='EXNESS_BID' WHERE tf=240")
    svc = Live02Service(feed)
    with pytest.raises(ValueError, match="4h 0/201"):
        svc.get_snapshot(period="ec02_native")
    assert not svc.get_snapshot()["meta"]["ec02"]["signal_ready"]
    from app.gold.service import aligned

    # Live02 closes H4 at the session boundary, independent of UTC modulo 4.
    m = now // 14400 * 14400 - 3600
    inputs = {
        sec: {"end": m + np.arange(-220, 242 * 60 // sec + 1) * sec}
        for sec in base.PERIODS
    }
    inputs[14400]["end"] = inputs[14400]["end"][:-1]
    assert aligned(inputs, np.array([m, m + 3600, m + 14400])).tolist() == [
        True,
        True,
        False,
    ]


def test_decision_persistence_heartbeat_and_frozen_warmup(db, tmp_path, monkeypatch):
    now = populate(db, tmp_path)
    monkeypatch.setattr(time, "time", lambda: now)
    feed = Live02Feed(db, tmp_path)
    f = tmp_path / "T-20798.csv"
    f.write_text(f"{SERVER},{SYMBOL},{now + 7200},200099,200141,{now},124\n")
    ingest_file(f, db)
    changed = Live02Service(feed, baseline_check=lambda ec: [14400])
    assert evaluate(changed)["state"] == "HISTORY_CHANGED"
    assert changed.get_live_tick()["meta"]["ec02"]["state"] == "HISTORY_CHANGED"
    sid = base.PRIMARY_STRATEGY_ID
    assert feed.paper_info(sid) == (None, None, 0)
    svc = Live02Service(feed)
    event = evaluate(svc)
    assert event["state"] == "READY"
    with connection(db) as cx:
        recorded = cx.execute("SELECT * FROM paper_risk").fetchone()
    assert recorded[0:2] == (sid, now // 60 * 60)
    assert recorded[2] > 0
    assert svc.get_live_tick()["meta"]["ec02"]["state"] == "MONITOR_STALE"

    def monitor(strategy, checked):
        (tmp_path / "monitor.json").write_text(
            json.dumps(dict(event, strategy=strategy, checked=checked))
        )
        return svc.get_live_tick()["meta"]["ec02"]["signal_ready"]

    assert not monitor("retired", now)
    assert not monitor(sid, now - 21)
    assert monitor(sid, now)
    assert evaluate(svc) == event
    with connection(db) as cx:
        assert cx.execute("SELECT * FROM paper_risk").fetchall() == [recorded]
