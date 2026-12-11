"""Independent cloud second-level XAUUSD BBO tick collector (Swissquote public feed).

Runs a lightweight HTTP Keep-Alive background thread on the backend server so the
web dashboard and paper execution engine have 24x7 independent second-level Bid/Ask
quotes with zero dependency on any local PC or MT4 terminal, and zero writes to
the read-only MongoDB database.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

import requests

SWISSQUOTE_BBO_URL = 'https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD'
DEFAULT_TICK_STORE_PATH = Path(__file__).resolve().parents[2] / 'data' / 'xauusd_ticks.jsonl'

BJ = timezone(timedelta(hours=8))
TZ2 = timezone(timedelta(hours=2))


def _parse_swissquote_bbo(payload: Any) -> tuple[int, float, float] | None:
    """Extract (ts_ms, bid, ask) from Swissquote public BBO JSON payload."""
    if not isinstance(payload, list) or not payload:
        return None
    best: tuple[int, float, float] | None = None
    for item in payload:
        if not isinstance(item, dict):
            continue
        ts_ms = int(item.get('ts') or int(time.time() * 1000))
        profiles = item.get('spreadProfilePrices') or []
        chosen = None
        for prof in profiles:
            if not isinstance(prof, dict):
                continue
            name = str(prof.get('spreadProfile', '')).lower()
            bid = prof.get('bid')
            ask = prof.get('ask')
            if bid is None or ask is None:
                continue
            bid_f, ask_f = float(bid), float(ask)
            if bid_f <= 500.0 or ask_f < bid_f or (ask_f - bid_f) > 15.0:
                continue
            if name == 'standard':
                chosen = (ts_ms, bid_f, ask_f)
                break
            if chosen is None:
                chosen = (ts_ms, bid_f, ask_f)
        if chosen is not None:
            best = chosen
            break
    return best


class XauusdTickFeed:
    """Thread-safe rolling second-level XAUUSD Bid/Ask collector + local JSONL store."""

    def __init__(
        self,
        store_path: Path | None = None,
        poll_interval_sec: float = 1.2,
        max_memory_ticks: int = 120_000,
        retention_hours: int = 48,
        auto_start: bool = True,
    ) -> None:
        self._store_path = store_path or DEFAULT_TICK_STORE_PATH
        self._poll_interval = max(0.5, float(poll_interval_sec))
        self._retention_sec = max(3600, int(retention_hours * 3600))
        self._lock = threading.Lock()
        # Each entry: (ts_ms, bid_cents, ask_cents)
        self._ticks: deque[tuple[int, int, int]] = deque(maxlen=max_memory_ticks)
        self._latest: dict[str, Any] | None = None
        self._last_error: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_persisted_sec: int = 0

        self._load_persisted_ticks()
        if auto_start and os.environ.get('XAUUSD_DISABLE_TICK_FEED') != '1':
            self.start()

    def _load_persisted_ticks(self) -> None:
        if not self._store_path.exists():
            return
        cutoff_ms = int((time.time() - self._retention_sec) * 1000)
        kept_lines: list[str] = []
        loaded: list[tuple[int, int, int]] = []
        try:
            with self._store_path.open('r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        ts_ms = int(rec['t'])
                        bc = int(rec['b'])
                        ac = int(rec['a'])
                        if ts_ms >= cutoff_ms and bc > 50000 and ac >= bc:
                            loaded.append((ts_ms, bc, ac))
                            kept_lines.append(line)
                    except Exception:
                        continue
        except Exception:
            return

        if loaded:
            with self._lock:
                for item in loaded[-self._ticks.maxlen:]:
                    self._ticks.append(item)
                last_ms, last_b, last_a = loaded[-1]
                self._latest = self._build_tick_dict(last_ms, last_b, last_a)
                self._last_persisted_sec = last_ms // 1000

        # Compact file on startup if pruned significantly
        try:
            if len(kept_lines) < len(loaded) + 1000 and self._store_path.stat().st_size > 2_000_000:
                tmp = self._store_path.with_suffix('.tmp')
                tmp.write_text('\n'.join(kept_lines) + ('\n' if kept_lines else ''), encoding='utf-8')
                tmp.replace(self._store_path)
        except Exception:
            pass

    @staticmethod
    def _build_tick_dict(ts_ms: int, bid_c: int, ask_c: int) -> dict[str, Any]:
        ts_sec = ts_ms / 1000.0
        bid = round(bid_c / 100.0, 2)
        ask = round(ask_c / 100.0, 2)
        mid = round((bid_c + ask_c) / 200.0, 2)
        spread = round((ask_c - bid_c) / 100.0, 2)
        dt_bj = datetime.fromtimestamp(ts_sec, BJ)
        dt_utc2 = datetime.fromtimestamp(ts_sec, TZ2)
        return {
            'ts_ms': int(ts_ms),
            'ts': int(ts_sec),
            'bid': bid,
            'ask': ask,
            'mid': mid,
            'spread': spread,
            'bid_cents': int(bid_c),
            'ask_cents': int(ask_c),
            'updated_at_bj': dt_bj.strftime('%Y-%m-%d %H:%M:%S'),
            'updated_at_utc2': dt_utc2.strftime('%Y-%m-%d %H:%M:%S'),
            'source': 'Swissquote 秒级实时',
        }

    def ingest_tick(self, ts_ms: int, bid: float, ask: float, persist: bool = True) -> dict[str, Any]:
        """Manually ingest a tick (used by collector loop and unit tests)."""
        bid_c = int(round(float(bid) * 100.0))
        ask_c = int(round(float(ask) * 100.0))
        if ask_c < bid_c:
            ask_c = bid_c
        tick = self._build_tick_dict(int(ts_ms), bid_c, ask_c)
        ts_sec = int(ts_ms) // 1000
        should_write = False
        with self._lock:
            if not self._ticks or int(ts_ms) >= self._ticks[-1][0]:
                self._ticks.append((int(ts_ms), bid_c, ask_c))
                self._latest = tick
                self._last_error = None
                if persist and ts_sec > self._last_persisted_sec:
                    self._last_persisted_sec = ts_sec
                    should_write = True
        if should_write:
            try:
                self._store_path.parent.mkdir(parents=True, exist_ok=True)
                with self._store_path.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'t': int(ts_ms), 'b': bid_c, 'a': ask_c}, separators=(',', ':')) + '\n')
            except Exception:
                pass
        return tick

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, name='xauusd-swissquote-feed', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _poll_loop(self) -> None:
        session = requests.Session()
        session.trust_env = False  # Always connect directly, bypass any shell HTTP_PROXY
        headers = {
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AlphaDesk-XAUUSD/1.0',
            'Accept': 'application/json',
            'Connection': 'keep-alive',
        }
        backoff = 0.0
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                resp = session.get(SWISSQUOTE_BBO_URL, headers=headers, timeout=(3.0, 4.0))
                if resp.status_code == 200:
                    parsed = _parse_swissquote_bbo(resp.json())
                    if parsed is not None:
                        ts_ms, bid, ask = parsed
                        self.ingest_tick(ts_ms, bid, ask, persist=True)
                        backoff = 0.0
                else:
                    with self._lock:
                        self._last_error = f'HTTP {resp.status_code}'
                    backoff = min(10.0, max(2.0, backoff * 1.5))
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)[:120]
                backoff = min(10.0, max(2.0, backoff * 1.5))
            elapsed = time.monotonic() - t0
            wait_s = max(0.25, (self._poll_interval + backoff) - elapsed)
            self._stop_event.wait(wait_s)
        session.close()

    def get_latest_tick(self, max_age_sec: float = 15.0) -> dict[str, Any] | None:
        with self._lock:
            if self._latest is None:
                return None
            out = dict(self._latest)
        age = max(0.0, time.time() - out['ts_ms'] / 1000.0)
        out['age_seconds'] = round(age, 1)
        out['is_fresh'] = bool(age <= max_age_sec)
        return out

    def get_minute_tick_map(self, since_ts: int) -> dict[int, list[tuple[int, int, int]]]:
        """Group ticks >= since_ts by minute start epoch (ts // 60 * 60)."""
        since_ms = int(since_ts) * 1000
        with self._lock:
            snapshot = list(self._ticks)
        by_min: dict[int, list[tuple[int, int, int]]] = {}
        for ts_ms, bc, ac in snapshot:
            if ts_ms < since_ms:
                continue
            m_start = (ts_ms // 60000) * 60
            by_min.setdefault(m_start, []).append((ts_ms, bc, ac))
        return by_min

    def get_ticks_after(self, since_ts: int) -> list[tuple[int, int, int]]:
        """Return ticks with timestamp >= since_ts (epoch seconds)."""
        since_ms = int(since_ts) * 1000
        with self._lock:
            return [item for item in self._ticks if item[0] >= since_ms]
