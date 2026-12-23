"""Atomic, reproducible XAUUSD Bid extracts for batch research. No tick expiry."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq

from app.gold.store import DB, ROOT, SERVER, SYMBOL, TF, connection


FORMAT = 2


def _write(cx, path, query, params):
    part = path.with_suffix(".part")
    cur = cx.execute(query, params)
    schema = pa.schema(
        [
            (f[0], pa.string() if f[0] == "origin" else pa.int64())
            for f in cur.description
        ],
        metadata={
            b"live_server": SERVER.encode(),
            b"dataset": b"XAUUSD_LIVE02_V2",
            b"symbol": SYMBOL.encode(),
            b"price": b"cents",
            b"ts": b"UTC seconds",
            b"wall": b"MT4 server clock (derived for Exness)",
        },
    )
    count = 0
    with pq.ParquetWriter(part, schema, compression="zstd") as out:
        while rows := cur.fetchmany(65536):
            out.write_table(
                pa.Table.from_arrays(
                    [pa.array(v, type=f.type) for v, f in zip(zip(*rows), schema)],
                    schema=schema,
                )
            )
            count += len(rows)
    if pq.read_metadata(part).num_rows != count:
        raise IOError("Parquet count mismatch")
    with open(part, "rb") as stream:
        sig = hashlib.file_digest(stream, "sha256").hexdigest()
        os.fsync(stream.fileno())
    part.replace(path)
    return dict(rows=count, sha256=sig)


def archive(db=DB, out=ROOT / "parquet"):
    """Publish one manifest last. Reuse completed UTC tick partitions if unchanged."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = out / "manifest.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    if previous.get("format") != FORMAT:
        previous = {}
    files = {}
    with connection(db) as cx:
        rev = cx.execute("SELECT n FROM revision").fetchone()[0]
        limit = cx.execute("SELECT coalesce(max(seq),0) FROM ticks").fetchone()[0]
        stamp = int(time.time())
        if (
            rev == previous.get("revision")
            and limit == previous.get("max_seq")
            and all((out / k).is_file() for k in previous.get("files", {}))
        ):
            return previous
        for tf in TF:
            name = f"bars-{tf}.parquet"
            if (
                rev == previous.get("revision")
                and (out / name).exists()
                and name in previous.get("files", {})
            ):
                files[name] = previous["files"][name]
                continue
            files[name] = _write(
                cx,
                out / name,
                "SELECT tf,wall,ts,o,h,l,c,volume,confirmed,origin FROM bars WHERE tf=? AND confirmed=1 ORDER BY ts",
                (tf,),
            )
        start = cx.execute("SELECT min(ts) FROM ticks").fetchone()[0]
        if start is not None:
            dirty = {
                r[0]
                for r in cx.execute(
                    "SELECT DISTINCT ts/86400 FROM ticks WHERE seq>?",
                    (previous.get("max_seq", 0),),
                )
            }
            for day in range(start // 86400, stamp // 86400 + 1):
                a = day * 86400
                name = datetime.fromtimestamp(a, timezone.utc).strftime(
                    "ticks-%Y-%m-%d.parquet"
                )
                changed = day in dirty
                if (
                    not changed
                    and name in previous.get("files", {})
                    and (out / name).exists()
                ):
                    files[name] = previous["files"][name]
                elif (
                    changed
                    or cx.execute(
                        "SELECT 1 FROM ticks WHERE ts>=? AND ts<? LIMIT 1",
                        (a, a + 86400),
                    ).fetchone()
                ):
                    files[name] = _write(
                        cx,
                        out / name,
                        "SELECT seq,ts,wall,bid,ask,gmt,clock_ms FROM ticks WHERE ts>=? AND ts<? ORDER BY ts,seq",
                        (a, a + 86400),
                    )
    meta = dict(
        format=FORMAT,
        source="XAUUSD_LIVE02_V2",
        live_server=SERVER,
        origins={
            "MT4": SERVER,
            "HST401": SERVER,
            "EC02_M1": "Live02 M3 aggregated from three closed native M1 bars",
            "EXNESS_BID": "Exness XAUUSD Bid, aggregated from M1",
        },
        ticks_source=SERVER,
        symbol=SYMBOL,
        as_of=stamp,
        revision=rev,
        max_seq=limit,
        price_unit="0.01 USD",
        source_clock="UTC, MT4 wall = New York + 7h for supplement",
        bars_filter="confirmed = 1",
        tick_order="ts,seq",
        files=files,
    )
    temp = path.with_suffix(".part")
    temp.write_text(json.dumps(meta, indent=2))
    temp.replace(path)
    return meta


if __name__ == "__main__":
    os.umask(0o077)
    result = archive()
    print("EC archive", result["revision"], result["max_seq"], len(result["files"]))
