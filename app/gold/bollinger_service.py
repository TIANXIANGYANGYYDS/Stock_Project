"""Independent M5 paper account on the common EC02 price feed."""

import numpy as np

from app.gold import bollinger, bollinger_engine
from app.gold.feed import Live02Feed
from app.gold.service import Live02Service
from app.services import xauusd_live_service as base


class BollingerService(Live02Service):
    sid = bollinger.SID
    strategy_meta = bollinger.META
    chart_period = "5m"
    required = (60, 300)
    warmup = {60: 1, 300: bollinger.PERIOD}
    feed_periods = (1, 5)
    monitor_name = "monitor_bb.json"
    risk_key = "plans"

    def __init__(self, feed=None):
        # Q's frozen recursive indicator seed is not an input to this model.
        super().__init__(feed or Live02Feed())

    @classmethod
    def alignment(cls, indicators, times):
        ok = np.ones(len(times), dtype=bool)
        for period, count in cls.warmup.items():
            ends = indicators[period]["end"]
            n = np.searchsorted(ends, times, side="right")
            ok &= (n >= count) & (
                ends[np.maximum(0, n - 1)] == times // period * period
            )
        return ok

    @staticmethod
    def _prepare(raw):
        ind, data = bollinger.analyze(raw[300])
        return {60: raw[60], 300: ind}, data

    def _replay_bars(self, times, ohlc, indicators, native, w_start, w_end):
        sel = slice(*np.searchsorted(times, [w_start, w_end]))
        minutes = times[sel].copy()
        if not len(minutes):
            raise LookupError("该区间暂无已收盘 M1")
        prices = np.rint(ohlc[sel] * 100).astype(np.int64)
        plans = native["plans"]
        boundaries = np.array(
            [t for t in plans if w_start <= t < w_end], dtype=np.int64
        )
        matched = {
            int(t): plans[t] for t in boundaries[self.alignment(indicators, boundaries)]
        }
        return minutes, {
            (self.sid, "lot001"): bollinger_engine.run(minutes, prices, matched)
        }

    def _simulate_ticks(
        self, minutes, native, ticks, events, offsets, risk, checkpoints
    ):
        # Only recorded plans are executable. Recalculating the display after a
        # bar correction must never change an existing position or an old fill.
        run = bollinger_engine.run(
            minutes,
            None,
            risk,
            ticks=ticks,
            offsets=offsets,
            checkpoint=checkpoints["lot001"] if checkpoints else None,
        )
        return {(self.sid, "lot001"): run}

    @staticmethod
    def _describe_market(quote, indicators, native):
        return [], []

    @staticmethod
    def _bar_fields(ind, j):
        fields = ("bb_upper", "bb_middle", "bb_lower", "day_high", "day_low")
        return dict(q_state="NONE", **{k: base._safe_round(ind[k][j]) for k in fields})

    @staticmethod
    def _proximity(*args):
        return None

    @staticmethod
    def _extra_fields(bundle):
        return {"bollinger": bundle["native"]["view"]}

    def _describe_execution(self, bundle, run, pos):
        if pos:
            return [], "HOLDING_" + pos["side"], "模拟持仓 · " + pos["pattern"]
        signal = bundle["native"]["view"]["signal"]
        return (
            [],
            "FLAT_FILTERED" if signal == "FLAT" else "FLAT_READY",
            "空仓 · 等待 M5 收盘确认"
            if signal == "FLAT"
            else "空仓 · 最近收盘已出现形态",
        )
