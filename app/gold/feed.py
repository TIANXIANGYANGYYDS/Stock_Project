"""Read-only feed for the online simulator. Never substitutes mid, Ask or a spread."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from app.gold.store import DB, FEED, SERVER, SYMBOL, connection, heartbeat

BJ = timezone(timedelta(hours=8))
_EC_CLOCK = timezone(timedelta(hours=2))


class Live02Feed:
    label = SERVER + " · " + SYMBOL

    def __init__(self, db=DB, folder=FEED, *, native_only=False):
        self.native_only = native_only
        self.db = Path(db)
        self.folder = Path(folder)

    def revision(self):
        with connection(self.db) as cx:
            return cx.execute("SELECT n FROM revision").fetchone()[0]

    def read_bars(self, periods=None):
        data = {}
        scope = " AND origin!='EXNESS_BID'" if self.native_only else ""
        with connection(self.db) as cx:
            revision = cx.execute("SELECT n FROM revision").fetchone()[0]
            # Stream into a contiguous array, without retaining half a million tuples.
            for tf in periods or (1, 3, 5, 15, 30, 60, 240, 1440):
                rows = cx.execute(
                    "SELECT ts,o,h,l,c,origin='EXNESS_BID',wall FROM bars "
                    "WHERE tf=? AND confirmed=1 AND origin IN ('EXNESS_BID','HST401','MT4','EC02_M1')"
                    + scope
                    + " ORDER BY ts",
                    (tf,),
                )
                arr = np.fromiter(rows, dtype=(np.int64, 7))
                if len(arr):
                    data[tf] = arr
        if not set(periods or (1, 5, 15, 30, 60, 240)) <= data.keys():
            raise LookupError("黄金 K 线未就绪，已暂停指标计算")
        end = data[1][-1, 0] + 60
        out = {}
        for tf, rows in data.items():
            period = tf * 60
            closed = rows[rows[:, 0] + period <= end]
            if not len(closed):
                raise LookupError("Live02 暂无可用的已收盘历史")
            starts = closed[:, 0]
            o, h, lo, c = closed[:, 1:5].T.copy() / 100.0
            out[period] = dict(
                start=starts.copy(),
                wall=closed[:, 6].copy(),
                supplement=closed[:, 5].astype(bool),
                end=starts + period,
                open=o,
                high=h,
                low=lo,
                close=c,
                minute_count=np.full(len(starts), tf, dtype=np.int64),
            )
        return revision, out

    def get_latest_tick(self, max_age_sec=15.0):
        with connection(self.db) as cx:
            row = cx.execute(
                "SELECT seq,ts,bid,ask,gmt FROM ticks ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        seq, ts, bc, ac, received = row
        age = time.time() - ts
        return dict(
            seq=seq,
            ts=ts,
            ts_ms=ts * 1000,
            age_seconds=round(max(0, age), 2),
            bid=bc / 100,
            ask=ac / 100,
            spread=(ac - bc) / 100,
            mid=(bc + ac) / 200,
            source=self.label,
            updated_at_bj=datetime.fromtimestamp(ts, BJ).strftime("%Y-%m-%d %H:%M:%S"),
            updated_at_utc2=datetime.fromtimestamp(ts, _EC_CLOCK).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            is_fresh=(
                -2 <= age <= max_age_sec
                and abs(ts - received) <= 15
                and heartbeat(self.folder) == 2
            ),
        )

    def get_ticks_after(self, since_ts):
        with connection(self.db) as cx:
            return cx.execute(
                "SELECT ts*1000,bid,ask FROM ticks WHERE ts>=? AND abs(ts-gmt)<=15 ORDER BY ts,seq",
                (int(since_ts),),
            ).fetchall()

    def earliest_new_tick(self, seq):
        with connection(self.db) as cx:
            return cx.execute(
                "SELECT min(+ts) FROM ticks WHERE seq>?", (seq,)
            ).fetchone()[0]

    def paper_info(self, strategy):
        """First recorded decision, last minute and total for this strategy only."""
        with connection(self.db) as cx:
            return cx.execute(
                "SELECT min(minute),max(minute),count(*) FROM decisions WHERE strategy=?",
                (strategy,),
            ).fetchone()

    def paper_events(self, strategy, since_ts, until_ts, *, risk=None, plans=None):
        """Use only decisions recorded live. Earlier ticks can protect a position
        but can never execute a decision that had not yet been observed.
        """
        ticks, events, offsets = {}, [], {}
        with connection(self.db) as cx:
            if plans is not None:
                for minute, side, stop, target, pattern in cx.execute(
                    "SELECT minute,side,stop,target,pattern FROM bollinger_plans "
                    "WHERE strategy=? AND minute BETWEEN ? AND ?",
                    (strategy, int(since_ts), int(until_ts)),
                ):
                    plans[minute] = dict(
                        side=side, stop=stop, target=target, pattern=pattern
                    )
            if risk is not None:
                risk.update(
                    cx.execute(
                        "SELECT minute,atr5_cents FROM paper_risk WHERE strategy=? AND minute BETWEEN ? AND ?",
                        (strategy, int(since_ts), int(until_ts)),
                    )
                )
            decisions = {
                minute: (seq, evaluated, entry, exit_signal)
                for minute, seq, evaluated, entry, exit_signal in cx.execute(
                    "SELECT minute,seq,evaluated,entry,q30_exit FROM decisions WHERE strategy=? "
                    "AND minute BETWEEN ? AND ? AND (entry != 0 OR q30_exit != 0)",
                    (strategy, int(since_ts), int(until_ts)),
                )
            }
            for seq, ts, bid, ask in cx.execute(
                "SELECT seq,ts,bid,ask FROM ticks WHERE ts>=? AND ts<? "
                "AND abs(ts-gmt)<=15 ORDER BY ts,seq",
                (int(since_ts), int(until_ts) + 60),
            ):
                minute = ts // 60 * 60
                group = ticks.setdefault(minute, [])
                d = decisions.get(minute)
                # No subsecond decision clock. Wait for a strictly later quote
                # in this minute, never carry an unfilled signal into the next.
                if d and seq > d[0] and ts > d[1]:
                    offsets[minute] = len(group)
                    events.append((minute, d[2], d[3], int(d[2] != 0)))
                    del decisions[minute]
                group.append((ts * 1000, bid, ask))
        return ticks, np.asarray(events, dtype=np.int64).reshape(-1, 4), offsets
