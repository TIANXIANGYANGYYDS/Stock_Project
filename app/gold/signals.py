"""Independent, read-only signal monitor. Persist the first valid evaluation per M1.
The live ledger records what was knowable then. Historical replay is separate.
"""

from __future__ import annotations
import argparse
import json
import logging
import os
import time
import numpy as np

from app.gold.service import Live02Service, STATES, SID
from app.gold.store import ROOT, connection, initialize, heartbeat
from app.services import xauusd_live_service as base


def evaluate(svc):
    sid = svc.sid
    feed = svc._tick_feed
    tick = feed.get_latest_tick()
    hb = heartbeat(feed.folder)
    if hb != 2:
        return dict(state="READ_ONLY_REQUIRED" if hb == 3 else "OFFLINE")
    if not tick or not tick["is_fresh"]:
        return dict(state="STALE" if tick else "WAIT_QUOTES")
    minute = tick["ts"] // 60 * 60
    if svc._revision != feed.revision():
        svc._tape_cache_ind = None
        svc._bundle_cache.clear()
    _, _, _, ind, native = svc._get_indicators()
    if 3600 in svc.required and not svc._h1:
        return dict(state="WAIT_H1")
    if svc._validation_start is None or not svc.alignment(ind, np.array([minute]))[0]:
        return dict(state="WAIT_HISTORY")
    if svc._changed:
        return dict(state="HISTORY_CHANGED")
    # Re-evaluate freshness after indicator computation. A new minute waits for new bars.
    tick = feed.get_latest_tick()
    if not tick or not tick["is_fresh"] or tick["ts"] // 60 * 60 != minute:
        return dict(state="STALE")
    plan = None
    entry = exit_signal = 0
    if sid == SID:
        events, gate = base._build_strategy_events(
            ind, native, base.STRATEGY_META[sid]["spec"], minute - 60, minute + 1
        )
        if len(events) and events[-1, 0] == minute:
            entry = int(events[-1, 1]) if gate[-1] else 0
            exit_signal = int(events[-1, 2])
    else:
        plan = native["plans"].get(minute)
        if plan is not None:
            entry = int(plan["side"])
    # Seal the decision against the observations available at commit time.
    # A delayed calculation must never place a past-minute signal.
    with connection(feed.db, write=True) as cx:
        now = int(time.time())
        latest = cx.execute(
            "SELECT seq,ts,gmt FROM ticks ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if (
            not latest
            or latest[1] // 60 * 60 != minute
            or not -2 <= now - latest[1] <= 15
            or abs(latest[1] - latest[2]) > 15
            or now >= minute + 60
            or heartbeat(feed.folder) != 2
        ):
            return dict(state="STALE")
        if cx.execute("SELECT n FROM revision").fetchone()[0] != svc._revision:
            return dict(state="WAIT_HISTORY")
        inserted = cx.execute(
            "INSERT OR IGNORE INTO decisions VALUES (?,?,?,?,?,?,?)",
            (
                sid,
                minute,
                latest[0],
                svc._revision,
                entry,
                exit_signal,
                now,
            ),
        )
        # Freeze risk parameters in the same transaction as the first decision.
        # A flat decision also stays flat after a history correction or restart.
        if inserted.rowcount and plan is not None:
            cx.execute(
                "INSERT INTO bollinger_plans VALUES(?,?,?,?,?,?)",
                (
                    sid,
                    minute,
                    entry,
                    int(plan["stop"]),
                    int(plan["target"]),
                    plan["pattern"],
                ),
            )
        elif inserted.rowcount and sid == SID:
            m5 = native[300]
            j = np.searchsorted(m5["end"], minute, side="right") - 1
            cx.execute(
                "INSERT INTO paper_risk VALUES(?,?,?)",
                (sid, minute, float(m5["atr"][j]) * 100),
            )
        entry, exit_signal, evaluated = cx.execute(
            "SELECT entry,q30_exit,evaluated FROM decisions WHERE strategy=? AND minute=?",
            (sid, minute),
        ).fetchone()
    return dict(
        state="READY",
        minute=minute,
        entry=entry,
        exit_signal=exit_signal,
        evaluated=evaluated,
    )


def _write_status(name, data):
    path = ROOT / name
    temp = path.with_suffix(".part")
    temp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False))
    temp.replace(path)


def run(*, bollinger=False):
    os.umask(0o077)
    initialize()
    if bollinger:
        from app.gold.bollinger_service import BollingerService
        from app.gold.feed import Live02Feed

        svc = BollingerService(Live02Feed(native_only=True))
    else:
        svc = Live02Service()
    sid = svc.sid
    paper_name = "paper_bb.json" if bollinger else "paper.json"
    feed = svc._tick_feed
    last = None
    last_save = 0
    paper_seq = 0
    event = {}
    while True:
        try:
            tick = feed.get_latest_tick()
            key = (
                heartbeat(feed.folder),
                feed.revision(),
                tick["ts"] // 60 if tick else 0,
                bool(tick and tick["is_fresh"]),
            )
            if last != key or time.monotonic() - last_save > 5:
                event = evaluate(svc)
                event.update(
                    strategy=sid, checked=int(time.time()), label=STATES[event["state"]]
                )
                _write_status(svc.monitor_name, event)
                last = key
                last_save = time.monotonic()
            if tick and tick["is_fresh"] and tick["seq"] != paper_seq:
                bundle = svc._compute_bundle()
                paper = {
                    "minute": tick["ts"] // 60 * 60,
                    "state": event.get("state"),
                    "decisions": bundle["ledger"][2],
                    "seq": tick["seq"],
                    "strategy": sid,
                    "checked": int(time.time()),
                    "paper_only": True,
                    "positions": {
                        size: bundle["runs"][sid, size]["position"]
                        for size in base.SIZING_SPECS
                    },
                }
                _write_status(paper_name, paper)
                paper_seq = tick["seq"]
            time.sleep(0.45)
        except Exception as exc:
            logging.error("EC02 signal check suspended (%s)", type(exc).__name__)
            time.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only Live02 signal monitor")
    parser.add_argument(
        "--bollinger", action="store_true", help="Monitor M5 Bollinger instead of Q"
    )
    run(bollinger=parser.parse_args().bollinger)
