"""Offline XAUUSD Bid history. The terminal is always authoritative per bar.

python -m app.gold.exness --archive /path/to/standard_archive \
    --db /path/to/exness.sqlite --source /path/to/source.json

Keep the monthly archive and the adjacent exness-daily directory for reruns.
Only a still-growing UTC day needs to be downloaded again.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import requests

from app.gold.store import TF, bar, connection, initialize, merge, utc

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
ORIGIN = "EXNESS_BID"
COLUMNS = ("start", "op", "high", "low", "cl", "tick_count")
ONE_DAY = timedelta(days=1)


def stamp(ts):
    return datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def url(period):
    folder = period.replace("-", "/")
    filename = period.replace("-", "_")
    return f"https://ticks.ex2archive.com/ticks/XAUUSD/{folder}/Exness_XAUUSD_{filename}.zip"


def wall_clock(timestamps):
    # Inverse of store.utc. A DST switch is outside the gold trading session.
    hours, inv = np.unique(timestamps // 3600, return_inverse=True)
    offsets = np.array(
        [
            7 * 3600
            + int(datetime.fromtimestamp(int(h) * 3600, NY).utcoffset().total_seconds())
            for h in hours
        ]
    )
    return timestamps + offsets[inv]


def day_complete(day, last_tick_ms, now):
    # Do not seal an archive that stopped in the middle of the expected
    # last minute, even if UTC midnight has since passed. Early closes
    # and missing dates need review instead of silently skipping a gap.
    if day >= datetime.fromtimestamp(now, UTC).date() or last_tick_ms % 60000 < 55000:
        return False
    last = last_tick_ms // 1000
    if day.weekday() == 4:  # Friday closes at 23:57 broker time.
        return bool(wall_clock(np.array([last]))[0] % 86400 >= 23 * 3600 + 57 * 60)
    return last % 86400 >= 23 * 3600 + 59 * 60


def monthly(archive):
    expected = date(2025, 6, 1)  # Include the strategy's June warmup.
    for path in sorted(archive.glob("20??-??-bid-minutes.npz")):
        period = path.name[:7]
        if period < "2025-06":
            continue
        meta = json.loads((archive / (period + ".json")).read_text())
        if period != expected.strftime("%Y-%m") or period != meta["period"]:
            raise ValueError(f"Missing or mislabelled month {expected:%Y-%m}")
        expected = (expected + timedelta(days=32)).replace(day=1)
        with np.load(path, allow_pickle=False) as rows:
            values = np.column_stack([rows[k] for k in COLUMNS]).astype(np.int64)
        if (
            len(values) != meta["minutes"]
            or int(values[:, 5].sum()) != meta["ticks"]
            or any(meta[k] for k in ("crossed", "back", "bid_negative"))
            or any(stamp(t)[:7] != period for t in values[[0, -1], 0])
        ):
            raise ValueError(f"Invalid Exness archive {period}")
        yield (
            values,
            dict(
                period=period,
                url=url(period),
                zip_sha256=meta["sha256"],
                npz_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                ticks=meta["ticks"],
                minutes=len(values),
            ),
        )


def fetch_day(day):
    # A missing archive must not be interpreted as a holiday or bridged over.
    with requests.get(url(day.isoformat()), stream=True, timeout=(8, 30)) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(262144):
            data.extend(chunk)
            if len(data) > 64 * 1024 * 1024:
                raise ValueError(f"Oversized Exness archive {day}")
        return data


def daily_minutes(raw, day, now):
    import pyarrow as pa
    import pyarrow.csv as csv

    types = {
        "Timestamp": pa.timestamp("ms", tz="UTC"),
        "Bid": pa.float64(),
        "Ask": pa.float64(),
        "Symbol": pa.string(),
    }
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = archive.infolist()
        if len(files) != 1 or files[0].file_size > 256 * 1024 * 1024:
            raise ValueError(f"Invalid Exness ZIP {day}")
        with archive.open(files[0]) as f:
            rows = csv.read_csv(
                f,
                convert_options=csv.ConvertOptions(
                    column_types=types, include_columns=list(types)
                ),
            )
    if (
        not len(rows)
        or any(col.null_count for col in rows.columns)
        or rows["Symbol"].unique().to_pylist() != ["XAUUSD"]
    ):
        raise ValueError(f"Invalid XAUUSD day {day}")
    ts = rows["Timestamp"].cast(pa.int64()).to_numpy()
    b, a = rows["Bid"].to_numpy(), rows["Ask"].to_numpy()
    if (
        np.any(np.diff(ts) < 0)
        or ts[-1] > now * 1000
        or any(stamp(t // 1000)[:10] != day.isoformat() for t in (ts[0], ts[-1]))
        or not np.all((0 < b) & (b <= a) & np.isfinite(a))
    ):
        raise ValueError(f"Invalid quotes or timestamp {day}")
    bid = np.rint(b * 1000).astype(np.int64)
    minutes, i, n = np.unique(ts // 60000, return_index=True, return_counts=True)
    values = np.column_stack(
        (
            minutes * 60,
            bid[i],
            np.maximum.reduceat(bid, i),
            np.minimum.reduceat(bid, i),
            bid[i + n - 1],
            n,
        )
    )
    # A delayed intraday file may stop in the middle of a minute. A later
    # tick is the watermark, never the host clock. Seal a past date only
    # after its UTC 23:59 minute (Friday gold closes at 23:57 broker time).
    complete = day_complete(day, int(ts[-1]), now)
    if not complete:
        values = values[:-1]
    return values, dict(
        period=day.isoformat(),
        url=url(day.isoformat()),
        zip_sha256=hashlib.sha256(raw).hexdigest(),
        ticks=len(ts),
        minutes=len(values),
        last_tick_ms=int(ts[-1]),
        complete=bool(complete),
    )


def read_day(day, cache, now):
    path = cache / f"{day}.npz"
    previous = None
    if path.exists():
        with np.load(path, allow_pickle=False) as z:
            previous, old = z["minutes"], json.loads(str(z["meta"]))
        if (
            old["period"] != day.isoformat()
            or old["data_sha256"] != hashlib.sha256(previous).hexdigest()
        ):
            raise ValueError(f"Invalid cached Exness day {day}")
        if old["complete"]:
            return previous, old
    raw = fetch_day(day)
    if raw is None:
        if previous is not None:
            return previous, old
        return None
    values, info = daily_minutes(raw, day, now)
    if previous is not None:
        if info["last_tick_ms"] < old["last_tick_ms"] or len(values) < len(previous):
            return previous, old
        if not np.array_equal(previous, values[: len(previous)]):
            raise ValueError(f"Exness revised previously closed minutes on {day}")
    info["data_sha256"] = hashlib.sha256(values).hexdigest()
    temp = path.with_suffix(".tmp.npz")
    np.savez_compressed(temp, minutes=values, meta=json.dumps(info))
    temp.replace(path)
    return values, info


def aggregate(values, walls, tf, watermark):
    # MT4 W1 starts on Sunday (Unix epoch is Thursday), D1 at midnight,
    # H4 at 01/05/09/13/17/21. Round the original milliprices only once.
    step = tf * 60
    anchor = {240: 3600, 10080: 3 * 86400}.get(tf, 0)
    bucket = ((walls - anchor) // step) * step + anchor
    starts = np.flatnonzero(np.r_[True, bucket[1:] != bucket[:-1]])
    ends = np.r_[starts[1:] - 1, len(values) - 1]
    _, o, h, lo, c, n = values.T
    output = np.column_stack(
        (
            bucket[starts],
            o[starts],
            np.maximum.reduceat(h, starts),
            np.minimum.reduceat(lo, starts),
            c[ends],
            np.add.reduceat(n, starts),
        )
    )
    output[:, 1:5] = (output[:, 1:5] + 5) // 10
    if utc(int(output[-1, 0]) + step) > watermark:
        output = output[:-1]
    return output


def native_start(cx, tf):
    return cx.execute(
        "SELECT min(wall) FROM bars WHERE tf=? AND confirmed=1 AND origin!='EXNESS_BID'",
        (tf,),
    ).fetchone()[0]


def finalize_prefix(db):
    """Once MT4 has finished backfilling, remove Exness-only session edges."""
    removed = {}
    with connection(db, write=True) as cx:
        for tf in TF:
            first = native_start(cx, tf)
            if first is None:
                continue
            n = cx.execute(
                "DELETE FROM bars WHERE tf=? AND origin='EXNESS_BID' AND wall>?",
                (tf, first - tf * 60),
            ).rowcount
            if n:
                removed[tf] = n
        if removed:
            cx.execute("UPDATE revision SET n=n+1 WHERE id=1")
    return removed


def build(archive, db, source, *, now=None):
    now = int(time.time()) if now is None else now
    cache = source.parent / "exness-daily"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    months = list(monthly(archive))
    if not months:
        raise ValueError("Missing Exness monthly history")
    frames, inputs = map(list, zip(*months))
    # A frozen monthly baseline may end mid-month, but not mid-session.
    last_meta = json.loads((archive / (inputs[-1]["period"] + ".json")).read_text())
    last_tick = datetime.fromisoformat(last_meta["utcl"]).replace(tzinfo=UTC)
    if int(last_tick.timestamp()) // 60 * 60 != int(
        frames[-1][-1, 0]
    ) or not day_complete(last_tick.date(), int(last_tick.timestamp() * 1000), now):
        raise ValueError("Monthly baseline ends on an incomplete UTC day")
    day = last_tick.date() + ONE_DAY
    while day <= datetime.fromtimestamp(now, UTC).date():
        if day.weekday() != 5:
            result = read_day(day, cache, now)
            if result is None:
                print(f"Awaiting Exness day {day}")
                break
            frame, info = result
            frames.append(frame)
            inputs.append(info)
            if not info["complete"]:
                print(f"Exness provisional day {day}, withheld last minute")
                break
        day += ONE_DAY
    values = np.concatenate(frames)
    t, o, h, lo, c, n = values.T
    if (
        np.any(np.diff(t) <= 0)
        or np.any(t % 60)
        or np.any(n <= 0)
        or np.any(lo <= 0)
        or np.any(lo > np.minimum(o, c))
        or np.any(h < np.maximum(o, c))
        or t[-1] + 60 > now
    ):
        raise ValueError("Invalid Exness M1 data")
    walls = wall_clock(t)
    if np.any(np.diff(walls) <= 0):
        raise ValueError("Non-monotone broker clock")
    watermark = int(t[-1]) + 60
    frames = {tf: aggregate(values, walls, tf, watermark) for tf in TF}
    manifest = dict(
        origin=ORIGIN,
        symbol="XAUUSD",
        price="Bid",
        unit="0.01 USD",
        timezone="UTC",
        broker_time="America/New_York + 7 hours",
        through_utc=stamp(watermark),
        sources=inputs,
        tf={},
    )
    for tf, data in frames.items():
        if len(data):
            manifest["tf"][str(tf)] = dict(
                rows=len(data),
                first_utc=stamp(utc(int(data[0, 0]))),
                last_utc=stamp(utc(int(data[-1, 0]))),
            )
    if source.exists():
        previous = json.loads(source.read_text())
        if (
            previous["origin"] != ORIGIN
            or previous["through_utc"] > manifest["through_utc"]
        ):
            raise ValueError("Refusing to regress or replace source manifest")
        by_period = {r["period"]: r for r in inputs}
        for record in previous["sources"]:
            if (
                record.get("complete", True)
                and by_period.get(record["period"]) != record
            ):
                raise ValueError(f"Sealed Exness source changed: {record['period']}")
    payload = json.dumps(manifest, sort_keys=True, indent=2).encode()
    digest = hashlib.sha256(payload).hexdigest()
    initialize(db)
    changed = 0
    with connection(db, write=True) as cx:
        # Exness may extend the prefix, never the Live02 session or its tail.
        for tf, data in frames.items():
            end = cx.execute(
                "SELECT max(wall) FROM bars WHERE tf=? AND origin=?", (tf, ORIGIN)
            ).fetchone()[0]
            if end is not None:
                if not len(data) or int(data[-1, 0]) < end:
                    raise ValueError(f"Refusing to regress M{tf} Exness coverage")
                data = data[np.searchsorted(data[:, 0], end, side="right") :]
            first = native_start(cx, tf)
            if first is not None:
                data = data[data[:, 0] + tf * 60 <= first]
            changed += merge(
                cx,
                (
                    bar((tf, *r), True, ORIGIN)
                    for i in range(0, len(data), 8192)
                    for r in data[i : i + 8192].tolist()
                ),
            )
        cx.execute(
            "INSERT OR IGNORE INTO imports VALUES(?,?,?,?)",
            (digest, ORIGIN, changed, int(time.time())),
        )
    temp = source.with_suffix(".json.tmp")
    temp.write_bytes(payload)
    temp.replace(source)
    return changed, manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "db", "source"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    changed, manifest = build(
        args.archive.resolve(), args.db.resolve(), args.source.resolve()
    )
    print("Changed bars:", changed, "through (exclusive):", manifest["through_utc"])
    print(json.dumps(manifest["tf"], indent=2))


if __name__ == "__main__":
    main()
