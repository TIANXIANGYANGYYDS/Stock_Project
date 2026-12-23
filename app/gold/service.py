"""One Bid history. Historical cost estimates never enter EC02 live simulation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time

import numpy as np

from app.gold import timeline
from app.gold.baseline import changed_periods
from app.gold.daily import summarize
from app.gold.feed import Live02Feed
from app.gold.store import DATASET, SERVER, SYMBOL, coverage, heartbeat
from app.services import xauusd_live_service as base

SID = base.PRIMARY_STRATEGY_ID
REQUIRED = base.PERIODS
STATES = {
    "REPLAY": "历史回测，不产生实时信号",
    "OFFLINE": "采集端离线，已暂停实时判断",
    "READ_ONLY_REQUIRED": "未通过只读权限检查，已暂停采集",
    "WAIT_H1": "等待原生 H1，暂停模拟",
    "WAIT_HISTORY": "等待各周期已收盘的 K 线同步",
    "WAIT_QUOTES": "等待 EC 双边报价，暂停模拟",
    "STALE": "报价过期，暂停实时判断",
    "MONITOR_STALE": "策略进程心跳异常，暂停新判断",
    "WAIT_DECISION": "等待策略进程确认本分钟的判断",
    "HISTORY_CHANGED": "原生预热数据发生变化，暂停新判断，等待核对",
    "READY": "只读行情正常，正在模拟",
}


def aligned(indicators, times):
    """At each decision boundary, every required native bar must already be closed."""
    out = np.ones(len(times), dtype=bool)
    for sec in REQUIRED:
        ends = indicators[sec]["end"]
        n = np.searchsorted(ends, times, side="right")
        out &= n >= 201
        # MT4 anchors H4 to the trading session. At a weekend the last
        # closed H4 can remain valid until the first new H4 closes.
        closed = ends[np.maximum(0, n - 1)]
        if sec == 14400:
            hours = indicators[3600]["end"]
            out &= (
                np.searchsorted(hours, times, side="right")
                - np.searchsorted(hours, closed, side="right")
            ) < 4
        else:
            out &= closed == times // sec * sec
    return out


class Live02Service(base.StrategyView):
    required = REQUIRED
    warmup = dict.fromkeys(REQUIRED, 201)
    feed_periods = None
    alignment = staticmethod(aligned)
    monitor_name = "monitor.json"
    risk_key = "risk"

    def __init__(self, feed=None, *, baseline_check=None):
        super().__init__(tick_feed=feed or Live02Feed())
        # Injected offline fixtures need not contain the production warmup.
        self._baseline_check = changed_periods if feed is None else baseline_check
        self._changed = []
        self._guard = threading.RLock()
        self._revision = -1
        self._seq = -1
        self._h1 = False
        self._paper = {}
        self._ledger = (None, None, 0)
        self._validation_start = None
        self._validation_note = ""
        self._views = {}
        self._native_prefix = {}

    def _monitor(self):
        try:
            m = json.loads((self._tick_feed.db.parent / self.monitor_name).read_text())
            return dict(
                strategy=m.get("strategy"),
                state=m["state"],
                checked=m["checked"],
                minute=m.get("minute"),
                fresh=m.get("strategy") == self.sid
                and 0 <= time.time() - m["checked"] <= 20,
            )
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            return None

    def status(self):
        try:
            info = coverage(self._tick_feed.db)
            info["heartbeat"] = heartbeat(self._tick_feed.folder)
            tick = self._tick_feed.get_latest_tick()
            info["fresh_quote"] = bool(tick and tick["is_fresh"])
            info["execution_mode"] = "PAPER_SIMULATION"
            info["strategy_id"] = self.sid
            info["live_trading_enabled"] = False
            start, last, count = self._tick_feed.paper_info(self.sid)
            info.update(paper_start_ts=start, paper_last_ts=last, paper_decisions=count)
            info["monitor"] = self._monitor()
            info["access"] = "read_only" if info["heartbeat"] == 2 else "unverified"
            return info
        except sqlite3.Error as exc:
            raise LookupError("Live02 行情库暂不可用") from exc

    def _load_history(self):
        rev, raw = self._tick_feed.read_bars(self.feed_periods)
        # Filter BEFORE initializing recursive indicators. Neither a long-history
        # cache nor its warmup may influence the Live02 validation or live signals.
        ec = {}
        for sec, series in raw.items():
            mask = ~series["supplement"]
            if mask.any():
                ec[sec] = {key: value[mask] for key, value in series.items()}
        self._changed = self._baseline_check(ec) if self._baseline_check else []
        self._h1 = 3600 in ec
        self._validation_start = None
        short = []
        for sec in self.required:
            count = len(ec[sec]["start"]) if sec in ec else 0
            minimum = self.warmup[sec]
            if count < minimum:
                short.append(f"{base.TF_LABELS[sec]} {count}/{minimum}")
        if short:
            self._validation_note = "Live02 原生已收盘 K 线不足，等待 " + "、".join(
                short
            )
        else:
            times = ec[60]["start"]
            ready = np.flatnonzero(self.alignment(ec, times))
            if len(ready):
                self._validation_start = int(times[ready[0]])
                self._validation_note = (
                    "仅用 Live02 已收盘行情预热和验证，缺少同期数据的信号跳过"
                )
                # Do not show any chart beyond the last native M1.
                for sec, series in list(ec.items()):
                    n = np.searchsorted(series["end"], times[-1] + 60, side="right")
                    if n:
                        ec[sec] = {key: value[:n] for key, value in series.items()}
                    else:
                        del ec[sec]
            else:
                self._validation_note = (
                    "Live02 原生各周期尚无满足预热要求的共同验证时段"
                )
        self._revision = rev
        self._native_prefix.clear()
        self._views.clear()
        self._bundle_cache.clear()
        self._tape_cache_ind = raw, ec

    def _get_indicators(self, period="dec_live"):
        if self._tape_cache_ind is None:
            self._load_history()
        ready = self._validation_start is not None
        if period == "ec02_native" and not ready:
            raise ValueError(self._validation_note)
        # An offline dashboard can preview the stored Bid history but cannot
        # run the live simulator or issue decisions until native data is ready.
        pure = ready and (period == "ec02_native" or period not in base.REPLAY_PERIODS)
        if pure in self._views:
            return self._views[pure]
        raw = self._tape_cache_ind[int(pure)]
        inds, native = self._prepare(raw)
        m = inds[60]
        ohlc = np.column_stack([m[c] for c in ("open", "high", "low", "close")])
        label = "Exness Bid" if m["supplement"][-1] else self._tick_feed.label
        self._views[pure] = m["start"], ohlc, label, inds, native
        return self._views[pure]

    @staticmethod
    def _prepare(raw):
        if any(len(raw[s]["start"]) <= base.ATR_PERIOD for s in REQUIRED):
            raise LookupError("Live02 指标预热历史不足")
        inds = {s: base._calc_qtrend_and_macd(bars) for s, bars in raw.items()}
        native = {
            s: base._calc_regime_cols(inds[s], s) for s in (300, 900) if s in inds
        }
        return inds, native

    def _paper_start(self, now_ts):
        return self._ledger[0] if self._ledger[0] is not None else now_ts // 60 * 60

    @staticmethod
    def _daily(bundle, run, pos, size, live_tick):
        qty = base.SIZING_SPECS[size]["qty_oz"]
        if bundle["replay"]:
            if "daily" not in bundle:
                bundle["daily"] = summarize(bundle["w_times"], run, qty)
            return bundle["daily"]
        as_of = max(int(time.time()), int((live_tick or {}).get("ts", 0)))
        if "timeline" in bundle and bundle["ledger"][0] is None:
            as_of = int(bundle["w_times"][-1])
        rows = summarize(bundle["w_times"], {**run, "position": pos}, qty, as_of=as_of)
        if "timeline" in bundle:
            return timeline.tag_days(bundle, run, rows)
        return rows

    def _timeline_bundle(self, paper):
        # A revision can change older bars. Within a revision the prefix is
        # immutable across all quote polls, including the first live decision.
        cutoff = paper["ledger"][0]
        end = min(cutoff, paper["w_end"]) if cutoff is not None else paper["w_end"]
        start = self._validation_start
        segment = None
        if start is not None and start < end:
            if end not in self._native_prefix:
                times, runs = self._replay_bars(
                    paper["times"],
                    paper["ohlc"],
                    paper["indicators"],
                    paper["native"],
                    start,
                    end,
                )
                self._native_prefix[end] = timeline.native_segment(
                    times,
                    runs[self.sid, "lot001"],
                    base.SIZING_SPECS["lot001"]["qty_oz"],
                )
            segment = self._native_prefix[end]
        return timeline.join(paper, segment)

    def _compute_bundle(self, period="dec_live", window_days=None):
        try:
            with self._guard:
                rev = self._tick_feed.revision()
                tick = self._tick_feed.get_latest_tick()
                seq = tick["seq"] if tick else 0
                ledger = self._tick_feed.paper_info(self.sid)
                if rev != self._revision:
                    self._tape_cache_ind = None
                    self._bundle_cache.clear()
                elif seq != self._seq or ledger != self._ledger:
                    # A new tick has no bearing on closed-bar historical simulations.
                    self._bundle_cache = {
                        k: v
                        for k, v in self._bundle_cache.items()
                        if k[1] in base.REPLAY_PERIODS
                    }
                self._seq = seq
                self._ledger = ledger
                self._seq_minute = tick["ts"] // 60 * 60 if tick else 0
                combined = period == timeline.PERIOD
                if combined:
                    # Never use a mixed-history preview to populate the EC02 ledger.
                    self._get_indicators("ec02_native")
                bundle = super()._compute_bundle(
                    timeline.PAPER if combined else period, window_days
                )
                bundle["strategy_id"] = self.sid
                bundle["native_h1"] = self._h1
                bundle["validation_ready"] = self._validation_start is not None
                bundle["validation_note"] = self._validation_note
                bundle["revision"] = self._revision
                bundle["ledger"] = ledger
                bundle["changed_periods"] = self._changed
                return self._timeline_bundle(bundle) if combined else bundle
        except sqlite3.Error as exc:
            raise LookupError("Live02 行情库暂不可用，未切换至其他报价") from exc

    def _history_key(self, indicators, before):
        # A correction or backfill can alter the recursive indicators. In that case
        # invalidate the checkpoint, even when the latest close did not change.
        digest = hashlib.blake2b(digest_size=16)
        for sec in self.required:
            ind = indicators[sec]
            n = np.searchsorted(ind["end"], before, side="left")
            for col in ("start", "open", "high", "low", "close"):
                digest.update(np.ascontiguousarray(ind[col][:n]))
        return digest.digest()

    def _replay_bars(self, times, ohlc, indicators, native, w_start, w_end):
        """Start flat. Use observed M1 Bid, never invent tick ordering or spread records."""
        meta = self.strategy_meta
        sel = slice(*np.searchsorted(times, [w_start, w_end]))
        minutes = times[sel].copy()
        if not len(minutes):
            raise LookupError("该区间暂无已收盘 M1")
        prices = np.rint(ohlc[sel] * 100).astype(np.int64)
        # Same closed-bar alignment as the live service. No signal carried across a gap.
        events, gate = base._build_strategy_events(
            indicators, native, meta["spec"], w_start - 60, w_end
        )
        ok = np.isin(events[:, 0], minutes) & aligned(indicators, events[:, 0])
        events, gate = events[ok], gate[ok]
        idx = np.searchsorted(minutes, events[:, 0])
        feats = np.zeros((len(minutes), 8), dtype=np.float64)
        for col, sec in enumerate((300, 900)):
            v = native[sec]
            for shift in (0, 60):
                j = np.searchsorted(v["end"], minutes + shift, side="right") - 1
                atr = v["atr"][np.maximum(0, j)]
                feats[:, col + (6 if shift else 0)] = np.where(
                    (j >= 0) & np.isfinite(atr), atr * 100, 0.0
                )
        runs = {}
        for size, cfg in base.SIZING_SPECS.items():
            runs[self.sid, size] = base._run_pure_points_paper_engine(
                minutes,
                prices,
                feats,
                events,
                idx,
                gate,
                meta["spec"],
                qty_oz=cfg["qty_oz"],
                sub_code=self.sid,
                sub_name=meta["short_name"],
                bid_ask_only=False,
            )
        return minutes, runs

    def _run_window(self, times, ohlc, indicators, native, w_start, w_end):
        # The most recent event may be at the end of the last confirmed M1.
        # Process observed ticks even while waiting for the next bar. Stops
        # on existing positions do not depend on another entry decision.
        w_end = max(w_end, self._seq_minute)
        saved = self._paper.pop(w_start, None)
        if saved:
            lower = self._tick_feed.earliest_new_tick(saved["seq"])
            if (
                self._validation_start is None
                or saved["since"] > w_end
                or (lower is not None and lower < saved["since"])
                or (
                    saved["rev"] != self._revision
                    and saved["history"]
                    != self._history_key(indicators, saved["since"])
                )
            ):
                saved = None
        since = saved["since"] if saved else w_start
        risk = {}
        if self._ledger[0] is not None and self._validation_start is not None:
            ticks, events, offsets = self._tick_feed.paper_events(
                self.sid, since, w_end, **{self.risk_key: risk}
            )
        else:
            ticks, events, offsets = {}, np.empty((0, 4), dtype=np.int64), {}
        tail = np.array(sorted(t for t in ticks if t <= w_end), dtype=np.int64)
        minutes = (
            np.concatenate((saved["times"], tail)) if saved and len(tail) else tail
        )
        checkpoints = (
            saved["checkpoints"]
            if saved and len(tail)
            else {sz: {} for sz in base.SIZING_SPECS}
        )
        if not len(minutes):
            minutes = np.array([max(w_start, w_end)], dtype=np.int64)
        runs = self._simulate_ticks(
            minutes,
            native,
            ticks,
            events,
            offsets,
            risk,
            checkpoints if len(tail) else None,
        )
        if len(tail):
            if len(self._paper) >= 6:
                self._paper.pop(next(iter(self._paper)))
            last = int(minutes[-1])
            history = (
                saved["history"]
                if saved and saved["since"] == last
                else self._history_key(indicators, last)
            )
            self._paper[w_start] = dict(
                seq=self._seq,
                since=last,
                rev=self._revision,
                times=minutes[:-1],
                checkpoints=checkpoints,
                history=history,
            )
        return minutes, runs

    def _simulate_ticks(
        self, minutes, native, ticks, events, offsets, risk, checkpoints
    ):
        meta = self.strategy_meta
        gate = events[:, 1] != 0
        idx = np.searchsorted(minutes, events[:, 0])
        feats = np.zeros((len(minutes), 12), dtype=float)
        for col, s in enumerate((300, 900)):
            v = native[s]
            j = np.searchsorted(v["end"], minutes, side="right") - 1
            atr = v["atr"][np.maximum(0, j)]
            feats[:, col] = feats[:, col + 6] = np.where(
                (j >= 0) & np.isfinite(atr), atr * 100, 0.0
            )
        for minute, value in risk.items():
            i = np.searchsorted(minutes, minute)
            if i < len(minutes) and minutes[i] == minute:
                feats[i, 0] = feats[i, 6] = value
        runs = {}
        for sz, cfg in base.SIZING_SPECS.items():
            runs[(self.sid, sz)] = base._run_pure_points_paper_engine(
                minutes,
                np.zeros((len(minutes), 4), dtype=np.int64),
                feats,
                events,
                idx,
                gate,
                meta["spec"],
                qty_oz=cfg["qty_oz"],
                sub_code=self.sid,
                sub_name=meta["short_name"],
                minute_ticks=ticks,
                event_offsets=offsets,
                bid_ask_only=True,
                checkpoint=checkpoints[sz] if checkpoints else None,
            )
        return runs

    def _build_meta(self, bundle, live_tick=None):
        tick = live_tick or self._tick_feed.get_latest_tick()
        replay = bundle["replay"]
        meta = super()._build_meta(bundle, None if replay else tick)
        start, last, count = bundle["ledger"]
        meta.update(
            strategy_id=self.sid,
            live_trading_enabled=False,
            paper_start_ts=start,
            paper_last_ts=last,
            paper_decisions=count,
        )
        if "timeline" in bundle:
            meta["timeline"] = dict(bundle["timeline"])
        m = bundle["indicators"][60]
        left, right = np.searchsorted(m["start"], [bundle["w_start"], bundle["w_end"]])
        times = m["start"][left:right]
        supplement = m["supplement"][left:right]
        added = int(np.count_nonzero(supplement))
        ec = times[~supplement]
        cost = base.REPLAY_COST_CENTS / 100 if replay else None
        meta["history"] = dict(
            dataset=DATASET,
            first_ts=int(times[0]) if len(times) else None,
            last_ts=int(times[-1]) if len(times) else None,
            exness_m1=added,
            ec02_m1=len(ec),
            ec02_first_ts=int(ec[0]) if len(ec) else None,
            ec02_last_ts=int(ec[-1]) if len(ec) else None,
            assumed_spread=cost,
            round_trip_cost_points=cost,
            spread_model="fixed_cost_030" if replay else "observed",
            validation_ready=bundle["validation_ready"],
            validation_note=bundle["validation_note"],
        )
        hb = heartbeat(self._tick_feed.folder)
        monitor = self._monitor() if not replay else None
        if replay:
            state = "REPLAY"
        elif hb != 2:
            state = "READ_ONLY_REQUIRED" if hb == 3 else "OFFLINE"
        elif 3600 in self.required and not bundle["native_h1"]:
            state = "WAIT_H1"
        elif not bundle["validation_ready"]:
            state = "WAIT_HISTORY"
        elif bundle["changed_periods"]:
            state = "HISTORY_CHANGED"
        elif not tick:
            state = "WAIT_QUOTES"
        elif not tick["is_fresh"]:
            state = "STALE"
        elif not self.alignment(
            bundle["indicators"], np.array([tick["ts"] // 60 * 60])
        )[0]:
            state = "WAIT_HISTORY"
        elif not monitor or not monitor["fresh"]:
            state = "MONITOR_STALE"
        elif (
            last != tick["ts"] // 60 * 60
            or monitor["minute"] != last
            or monitor["state"] != "READY"
        ):
            state = "WAIT_DECISION"
        else:
            state = "READY"
        meta["is_live_fresh"] = bool(meta["is_tick_live"] and hb == 2)
        meta["data_source"] = (
            " · ".join(
                name
                for name, used in [
                    (self._tick_feed.label, len(ec)),
                    ("Exness Bid", added),
                ]
                if used
            )
            or self._tick_feed.label
        )
        meta["ec02"] = dict(
            server=SERVER,
            symbol=SYMBOL,
            collector_ready=hb == 2,
            native_h1=bundle["native_h1"],
            state=state,
            label=STATES[state],
            signal_ready=state == "READY",
            monitor_fresh=bool(monitor and monitor["fresh"]),
            changed_periods=bundle["changed_periods"],
            revision=bundle["revision"],
            last_tick_epoch=tick["ts"] if tick else None,
            last_closed_m1_epoch=bundle["latest_ts"],
            tick_count=tick["seq"] if tick else 0,
            chart_price="Bid",
            execution="bid_bar_replay" if replay else "observed_bid_ask",
        )
        return meta

    def get_snapshot(self, *args, **kwargs):
        result = super().get_snapshot(*args, **kwargs)
        info = result["meta"]["ec02"]
        if result["meta"]["execution_mode"] == "BAR_REPLAY":
            result["strategy"]["badge"] = "历史回放"
            result["strategy_cards"][0]["badge"] = "历史回放"
            result["signal_proximity"] = None
            pos = result["live_execution"]["position"]
            label = ("持多" if pos["side"] == "LONG" else "持空") if pos else "空仓"
            result["live_execution"].update(
                status="BAR_REPLAY", status_label="回放期末" + label
            )
            return result
        if not info["signal_ready"]:
            result["live_execution"].update(
                status=info["state"], status_label=info["label"]
            )
            result["signal_proximity"] = None
            if not result["meta"]["history"]["validation_ready"]:
                result["signal_matrix"] = []
                result["condition_checks"] = []
                result["regime_states"] = []
        if "timeline" in result["meta"]:
            timeline.sync_quote(result)
        elif not info["tick_count"] or not result["meta"]["paper_decisions"]:
            result["equity_curve"] = []
        return result

    def get_live_tick(
        self, sizing="lot001", timeframe="15m", period="dec_live", window_days=None
    ):
        # The live endpoint never returns the replay account or its assumed spread.
        if period in base.REPLAY_PERIODS:
            period = "dec_live"
        result = super().get_live_tick(sizing, timeframe, period, window_days)
        if "timeline" in result["meta"]:
            timeline.sync_quote(result)
        if not result["meta"]["ec02"]["signal_ready"]:
            result["signal_proximity"] = None
        return result

    def list_strategies(self, *args, **kwargs):
        result = super().list_strategies(*args, **kwargs)
        if result["meta"]["execution_mode"] == "BAR_REPLAY":
            result["strategies"][0]["badge"] = "历史回放"
        else:
            result["quote"] = self._apply_live_tick_overlay(
                result["quote"], None, {}, "lot001", self._tick_feed.get_latest_tick()
            )[0]
        return result
