"""One XAUUSD Bid series. Preserve the source of every bar, prices in cents."""

from __future__ import annotations

import csv
import hashlib
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

DATASET = "XAUUSD_LIVE02_V2"
SERVER, SYMBOL = "ECMarkets-Live02", "XAUUSD"
ROOT = Path(__file__).resolve().parents[2] / ".local/ec_live02"
FEED = ROOT / "desktop/prefix10/drive_c/Live02/MQL4/Files/EC02"
DB = ROOT / "live02.sqlite"
TF = (1, 3, 5, 15, 30, 60, 240, 1440, 10080)
NY = ZoneInfo("America/New_York")
UTC = timezone.utc
COLUMN_NAMES = ("tf", "wall", "open", "high", "low", "close", "volume")
SCHEMA = """
CREATE TABLE IF NOT EXISTS dataset(
 id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL, server TEXT NOT NULL, symbol TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bars(
 tf INTEGER,wall INTEGER,ts INTEGER,o INTEGER,h INTEGER,l INTEGER,c INTEGER,
 volume INTEGER,confirmed INTEGER,origin TEXT NOT NULL CHECK(origin IN ('HST401','MT4','EXNESS_BID','EC02_M1')),PRIMARY KEY(tf,wall)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS bar_utc ON bars(tf,ts);
CREATE TABLE IF NOT EXISTS ticks(
 seq INTEGER PRIMARY KEY,ts INTEGER,wall INTEGER,bid INTEGER,ask INTEGER,
 gmt INTEGER,clock_ms INTEGER);
CREATE INDEX IF NOT EXISTS quote_time ON ticks(ts);
CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY,inode INTEGER,pos INTEGER);
CREATE TABLE IF NOT EXISTS imports(hash TEXT PRIMARY KEY,origin TEXT,rows INTEGER,loaded INTEGER);
CREATE TABLE IF NOT EXISTS revision(id INTEGER PRIMARY KEY, n INTEGER);
INSERT OR IGNORE INTO revision VALUES (1,0);
CREATE TABLE IF NOT EXISTS paper_risk(
 strategy TEXT,minute INTEGER,atr5_cents REAL NOT NULL,PRIMARY KEY(strategy,minute)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bollinger_plans(
 strategy TEXT,minute INTEGER,side INTEGER NOT NULL,stop INTEGER NOT NULL,target INTEGER NOT NULL,
 pattern TEXT NOT NULL,PRIMARY KEY(strategy,minute)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS decisions(
 strategy TEXT,minute INTEGER,seq INTEGER,revision INTEGER,entry INTEGER,q30_exit INTEGER,
 evaluated INTEGER,PRIMARY KEY(strategy,minute)) WITHOUT ROWID;
"""
UPSERT = """
INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(tf,wall) DO UPDATE SET
 ts=excluded.ts,o=excluded.o,h=excluded.h,l=excluded.l,c=excluded.c,
 volume=excluded.volume,confirmed=excluded.confirmed,origin=excluded.origin
WHERE excluded.confirmed>=bars.confirmed
 AND (bars.origin='EXNESS_BID' OR excluded.origin='MT4'
      OR (bars.origin='HST401' AND excluded.origin='HST401')
      OR (bars.origin='EC02_M1' AND excluded.origin='EC02_M1'))
 AND (excluded.o,excluded.h,excluded.l,excluded.c,excluded.volume,excluded.confirmed,excluded.origin)
 != (bars.o,bars.h,bars.l,bars.c,bars.volume,bars.confirmed,bars.origin)
"""


@contextmanager
def connection(db=DB, *, write=False):
    db = Path(db)
    if write:
        db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    cx = sqlite3.connect(
        db.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=10
    )
    try:
        if write:
            cx.execute("PRAGMA synchronous=FULL")
        else:
            cx.execute("PRAGMA query_only=1")
        cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if cx.execute(
            "SELECT name,server,symbol FROM dataset WHERE id=1"
        ).fetchone() != (DATASET, SERVER, SYMBOL):
            raise sqlite3.DatabaseError("Wrong gold dataset")
        yield cx
        cx.commit()
    except BaseException:
        cx.rollback()
        raise
    finally:
        cx.close()


def initialize(db=DB):
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cx = sqlite3.connect(db)
    try:
        tables = {
            r[0]
            for r in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if tables and (
            "dataset" not in tables
            or cx.execute(
                "SELECT name,server,symbol FROM dataset WHERE id=1"
            ).fetchone()
            != (DATASET, SERVER, SYMBOL)
        ):
            raise sqlite3.DatabaseError("Refusing to relabel an existing database")
        os.chmod(db, 0o600)
        cx.execute("PRAGMA journal_mode=WAL")
        cx.executescript(SCHEMA)
        cx.execute(
            "INSERT OR IGNORE INTO dataset VALUES(1,?,?,?)", (DATASET, SERVER, SYMBOL)
        )
        cx.commit()
    finally:
        cx.close()


@lru_cache(maxsize=16384)
def _hour_offset(hour):
    # Live02 winter UTC+2, summer UTC+3 following US switches. Keep raw wall time
    # so calendar assumptions can be rechecked. No fabricated milliseconds.
    ny = datetime.fromtimestamp(hour * 3600, UTC).replace(tzinfo=None) - timedelta(
        hours=7
    )
    return int((timedelta(hours=7) + ny.replace(tzinfo=NY).utcoffset()).total_seconds())


def utc(wall):
    return wall - _hour_offset(wall // 3600)


def bar(values, confirmed, origin):
    tf, wall, o, h, lo, c, v = (int(i) for i in values)
    if (
        tf not in TF
        or wall % 60
        or wall < 946684800
        or wall > time.time() + 11000
        or min(o, c) < lo
        or max(o, c) > h
        or not 0 < lo <= h < 100000000
        or v < 0
    ):
        raise ValueError("Invalid EC bar")
    return tf, wall, utc(wall), o, h, lo, c, v, int(confirmed), origin


def merge(cx, rows):
    # MT4 has no online M3. Only aggregate three complete Live02 M1 bars.
    buckets = set()

    def validated():
        for row in rows:
            if row[9] not in {"MT4", "HST401", "EXNESS_BID"}:
                raise ValueError("Unsupported gold source")
            if row[0] == 1 and row[8] and row[9] != "EXNESS_BID":
                buckets.add(row[1] // 180 * 180)
            yield row

    before = cx.total_changes
    cx.executemany(UPSERT, validated())
    if cx.total_changes > before and buckets:

        def triples():
            for wall in sorted(buckets):
                m = cx.execute(
                    "SELECT o,h,l,c,volume FROM bars WHERE tf=1 AND wall>=? AND wall<? "
                    "AND confirmed=1 AND origin IN ('MT4','HST401') ORDER BY wall",
                    (wall, wall + 180),
                ).fetchall()
                if len(m) == 3:
                    yield bar(
                        (
                            3,
                            wall,
                            m[0][0],
                            max(r[1] for r in m),
                            min(r[2] for r in m),
                            m[2][3],
                            sum(r[4] for r in m),
                        ),
                        True,
                        "EC02_M1",
                    )

        cx.executemany(UPSERT, triples())
    changed = cx.total_changes - before
    if changed:
        cx.execute("UPDATE revision SET n=n+1 WHERE id=1")
    return changed


def import_history(path, expected_hash, db=DB):
    import io

    # Input is the validated, closed-bar export from Live02, denominated in USD.
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_hash:
        raise ValueError("CSV SHA256 mismatch")
    rows = csv.reader(io.StringIO(raw.decode("ascii")))
    if tuple(next(rows)) != COLUMN_NAMES:
        raise ValueError("Unexpected EC header")
    parsed = []
    last = {}
    for values in rows:
        if len(values) != 7 or not all(
            re.fullmatch(r"[0-9]{1,6}\.[0-9]{2}", x) for x in values[2:6]
        ):
            raise ValueError("Expected decimal Live02 prices with two digits")
        prices = [x.replace(".", "") for x in values[2:6]]
        b = bar((*values[:2], *prices, values[-1]), True, "HST401")
        if b[0] == 3 or b[7] <= 0 or utc(b[1] + b[0] * 60) > time.time():
            raise ValueError("Expected a closed native Live02 bar")
        if b[1] <= last.get(b[0], 0):
            raise ValueError("Duplicate or nonmonotone EC history")
        last[b[0]] = b[1]
        parsed.append(b)
    if not parsed:
        raise ValueError("Empty EC history")
    with connection(db, write=True) as cx:
        if cx.execute("SELECT 1 FROM imports WHERE hash=?", (digest,)).fetchone():
            return 0
        count = merge(cx, parsed)
        cx.execute(
            "INSERT INTO imports VALUES (?,?,?,?)",
            (digest, "HST401", len(parsed), int(time.time())),
        )
        return count


def parse_line(line, kind):
    fields = line.decode("ascii").strip().split(",")
    if fields[:2] != [SERVER, SYMBOL]:
        raise ValueError("Unexpected EC source")
    if kind == "B":
        row = bar(fields[2:], True, "MT4")
        if utc(row[1] + row[0] * 60) > time.time() or row[0] == 3 or row[7] <= 0:
            raise ValueError("Expected a closed native Live02 bar")
        return row
    wall, bid, ask, gmt, clock = map(int, fields[2:])
    ts = utc(wall)
    if not (
        0 < bid <= ask < 100000000
        and 0 <= clock <= 4294967295
        and 946684800 <= ts <= time.time() + 5
        and gmt <= time.time() + 5
    ):
        raise ValueError("Invalid EC quote")
    return ts, wall, bid, ask, gmt, clock


def ingest_file(path, db=DB):
    """Atomic log byte offsets preserve repeated ticks within a second after restart."""
    if path.is_symlink() or not re.fullmatch("[BT]-[0-9]{4,6}\\.csv", path.name):
        raise ValueError("Unexpected EC spool filename")
    st = path.stat()
    with connection(db) as cx:
        prev = cx.execute(
            "SELECT inode,pos FROM files WHERE name=?", (path.name,)
        ).fetchone()
    inode, pos = prev or (st.st_ino, 0)
    if inode != st.st_ino or st.st_size < pos:
        raise ValueError("EC spool was replaced or truncated")
    if st.st_size == pos:
        return 0
    with path.open("rb") as f:
        f.seek(pos)
        block = f.read(524288)
    end = block.rfind(b"\n") + 1
    if not end:
        if len(block) > 2048:
            raise ValueError("Oversized EC record")
        return 0
    kind = path.name[0]
    rows = [parse_line(line, kind) for line in block[:end].splitlines() if line]
    with connection(db, write=True) as cx:
        if (
            prev
            != cx.execute(
                "SELECT inode,pos FROM files WHERE name=?", (path.name,)
            ).fetchone()
        ):
            return 0
        if kind == "T":
            cx.executemany(
                "INSERT INTO ticks(ts,wall,bid,ask,gmt,clock_ms) VALUES (?,?,?,?,?,?)",
                rows,
            )
        else:
            merge(cx, rows)
        cx.execute(
            "INSERT OR REPLACE INTO files VALUES(?,?,?)", (path.name, inode, pos + end)
        )
    return len(rows)


def heartbeat(folder=FEED):
    try:
        name, sym, ready, now, _ = (
            (folder / "status.csv").read_text("ascii").strip().split(",")
        )
        age = int(time.time()) - int(now)
        if (name, sym) == (SERVER, SYMBOL) and -2 <= age <= 15:
            return int(ready)
    except (OSError, ValueError):
        pass
    return -1


def coverage(db=DB):
    with connection(db) as cx:
        stats = cx.execute(
            "SELECT tf,count(*),sum(confirmed),min(wall),max(wall),max(CASE WHEN confirmed THEN ts END), "
            "sum(confirmed AND origin='EXNESS_BID'), "
            "min(CASE WHEN confirmed AND origin IN ('MT4','HST401','EC02_M1') THEN ts END) "
            "FROM bars GROUP BY tf"
        ).fetchall()
        end = cx.execute(
            "SELECT seq,ts FROM ticks ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        begin = cx.execute("SELECT ts FROM ticks ORDER BY seq LIMIT 1").fetchone()
        rev = cx.execute("SELECT n FROM revision WHERE id=1").fetchone()[0]

    def fmt(t):
        return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M")

    return dict(
        server=SERVER,
        dataset=DATASET,
        symbol=SYMBOL,
        revision=rev,
        heartbeat=heartbeat(),
        bars={
            str(r[0]): dict(
                count=r[1],
                confirmed=r[2],
                exness_confirmed=r[6],
                ec_confirmed=r[2] - r[6],
                first_ec_utc=r[7],
                first_wall=fmt(r[3]),
                last_wall=fmt(r[4]),
                last_confirmed=r[5],
            )
            for r in stats
        },
        tick_count=end[0] if end else 0,
        first_tick=begin[0] if begin else None,
        last_tick=end[1] if end else None,
    )
