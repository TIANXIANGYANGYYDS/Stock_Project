"""Tail the collector's own quote files only. No terminal configuration or log access."""

import logging
import os
import time
from app.gold.store import FEED, ingest_file, initialize


def run():
    os.umask(0o077)
    initialize()
    known = {}
    errors = {}
    next_scan = 0
    paths = []
    while True:
        if time.monotonic() >= next_scan:
            paths = sorted(
                FEED.glob("[TB]-*.csv"),
                key=lambda p: (not p.name.startswith("T"), p.name),
            )
            next_scan = time.monotonic() + 2
        busy = False
        for p in paths:
            try:
                st = p.stat()
                ver = (st.st_ino, st.st_size)
                if known.get(p) == ver:
                    continue
                if ingest_file(p):
                    busy = True
                else:
                    known[p] = ver
                errors.pop(p, None)
            except Exception as exc:
                if time.monotonic() > errors.get(p, 0):
                    logging.error(
                        "EC02 import stopped at uncommitted record: %s (%s)",
                        p.name,
                        type(exc).__name__,
                    )
                    errors[p] = time.monotonic() + 60
        time.sleep(0.02 if busy else 0.18)


if __name__ == "__main__":
    run()
