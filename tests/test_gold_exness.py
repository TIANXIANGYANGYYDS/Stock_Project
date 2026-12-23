"""No network access: byte-for-byte ZIP fixtures exercise the daily importer."""

import hashlib
import io
import json
import zipfile
from datetime import date, datetime, timezone

import numpy as np
import pytest

from app.gold import exness
from app.gold.store import bar, connection, initialize, merge, utc


def ts(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


def zipped(day, quotes, symbol="XAUUSD"):
    f = io.BytesIO()
    csv = "Symbol,Timestamp,Bid,Ask\n" + "".join(
        f"{symbol},{day} {clock}Z,{bid:.3f},{bid + 0.08:.3f}\n" for clock, bid in quotes
    )
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("quotes.csv", csv)
    return f.getvalue()


@pytest.mark.parametrize(
    "start,shift", [("2025-06-01T22:00", 3), ("2025-12-07T23:00", 2)]
)
def test_mt4_boundaries_and_rounding(start, shift):
    t = ts(start)
    rows = np.array(
        [[t, 1005, 1039, 1004, 1022, 2], [t + 60, 1022, 1062, 1010, 1055, 3]]
    )
    walls = exness.wall_clock(rows[:, 0])
    assert list(walls) == [t + shift * 3600, t + shift * 3600 + 60]
    assert [utc(int(w)) for w in walls] == [t, t + 60]
    for tf, earlier in ((3, 0), (60, 0), (240, 0), (1440, 3600), (10080, 90000)):
        stop = t - earlier + tf * 60
        assert exness.aggregate(rows, walls, tf, stop - 1).size == 0
        assert exness.aggregate(rows, walls, tf, stop).tolist() == [
            [int(walls[0]) - earlier, 101, 106, 100, 106, 5]
        ]


def test_delayed_day_excludes_partial_minute():
    day = date(2025, 6, 29)
    quotes = [
        ("23:58:10.053", 3000.015),
        ("23:58:20.013", 3000.017),
        ("23:59:05.728", 3000.111),
    ]
    now = ts("2025-06-30T00:30")
    values, info = exness.daily_minutes(zipped(day, quotes), day, now)
    assert not info["complete"]
    assert values.tolist() == [
        [ts("2025-06-29T23:58"), 3000015, 3000017, 3000015, 3000017, 2]
    ]
    with pytest.raises(ValueError, match="Invalid XAUUSD"):
        exness.daily_minutes(zipped(day, quotes, "XAUUSDm"), day, now)
    with pytest.raises(ValueError, match="Invalid quotes"):
        exness.daily_minutes(zipped(day, quotes[::-1]), day, now)


def test_replay_append_native_priority_and_regression(tmp_path, monkeypatch):
    # Frozen monthly asset through Friday. Subsequent days are daily ZIPs.
    db = tmp_path / "prices.sqlite"
    source = tmp_path / "source.json"
    month_end = ts("2025-06-27T20:57")
    meta = dict(
        period="2025-06",
        ticks=1,
        minutes=1,
        crossed=0,
        back=0,
        bid_negative=0,
        utcl="2025-06-27 20:57:59.005",
        sha256="a" * 64,
    )
    (tmp_path / "2025-06.json").write_text(json.dumps(meta))
    np.savez_compressed(
        tmp_path / "2025-06-bid-minutes.npz",
        start=[month_end],
        op=[1001],
        high=[1006],
        low=[1000],
        cl=[1005],
        tick_count=[1],
    )
    monday = date(2025, 6, 30)
    quotes = [
        ("00:00:01.001", 3000.111),
        ("00:01:00.043", 3000.101),
        ("00:02:01.023", 3000.501),
    ]
    seen = []

    def fetch(day):
        seen.append(day)
        if day == monday:
            return zipped(day, quotes)
        return zipped(day, [("23:59:59.505", 3000.101)])

    monkeypatch.setattr(exness, "fetch_day", fetch)
    initialize(db)
    clock = ts("2025-06-30T03:00")
    with connection(db, write=True) as cx:
        merge(
            cx,
            [
                bar((1, clock, 9, 9, 9, 9, 3), True, "MT4"),
                bar((1, clock + 60, 10, 10, 10, 10, 3), False, "HST401"),
            ],
        )

    def refresh():
        return exness.build(tmp_path, db, source, now=ts("2025-06-30T00:30"))

    changed, manifest = refresh()
    assert changed and manifest["through_utc"] == "2025-06-30T00:02:00Z"
    assert seen == [date(2025, 6, 29), monday]
    assert refresh()[0] == 0 and seen[-2:] == [monday, monday]
    quotes.append(("00:03:04.504", 3001.321))
    assert refresh()[0] == 1  # Only M3. Native M1 owns its entire interval.
    with connection(db) as cx:
        assert cx.execute(
            "SELECT c,confirmed,origin FROM bars WHERE tf=1 AND wall>=? ORDER BY wall",
            (clock,),
        ).fetchall() == [(9, 1, "MT4"), (10, 0, "HST401")]
        assert cx.execute("SELECT count(*) FROM ticks").fetchone() == (0,)
        assert cx.execute(
            "SELECT rows FROM imports WHERE hash=?",
            (hashlib.sha256(source.read_bytes()).hexdigest(),),
        ).fetchone() == (1,)
    before = source.read_bytes()
    quotes.pop()
    assert refresh()[0] == 0 and source.read_bytes() == before
    quotes.append(("00:03:12.504", 3001.321))
    quotes[0] = ("00:00:01.001", 3003.123)
    with pytest.raises(ValueError, match="revised previously closed"):
        refresh()
    assert source.read_bytes() == before


def test_finalize_removes_exness_outside_early_prefix(tmp_path):
    db = tmp_path / "prefix.sqlite"
    initialize(db)
    t = ts("2025-06-30T03:00")
    with connection(db, write=True) as cx:
        merge(
            cx,
            [
                bar((1, t + i * 60, 10, 10, 10, 10, 3), True, "EXNESS_BID")
                for i in range(4)
            ],
        )
        merge(cx, [bar((1, t + 60, 11, 11, 11, 11, 1), True, "MT4")])
    assert exness.finalize_prefix(db) == {1: 2}
    assert not exness.finalize_prefix(db)
    with connection(db) as cx:
        assert cx.execute(
            "SELECT c,origin FROM bars WHERE tf=1 order by wall"
        ).fetchall() == [(10, "EXNESS_BID"), (11, "MT4")]
