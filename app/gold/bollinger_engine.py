"""Single-ounce M5 Bollinger simulation. Prices and account values are cents."""

from dataclasses import dataclass, replace

import numpy as np

from app.services import xauusd_live_service as base


@dataclass
class _Position:
    side: int
    entry: int
    entry_ts: int
    expires_ts: int
    stop: int
    target: int
    pattern: str
    mfe: int = 0
    quote: int = 0
    ts: int = 0

    def observe(self, ts, quote):
        """Observe an executable price. A gap fills here, never at a skipped level."""
        self.ts, self.quote = ts, quote
        self.mfe = max(self.mfe, self.side * (quote - self.entry))
        if ts >= self.expires_ts:
            return "60 分钟到时平仓"
        if self.side * (quote - self.stop) <= 0:
            return "形态止损"
        if self.side * (quote - self.target) >= 0:
            return "轨道止盈"

    def replay(self, minute, bar):
        # OHLC is Bid. Short exits pay the historical spread exactly once.
        o, high, low, close = map(int, bar)
        shift = 0 if self.side == 1 else base.REPLAY_COST_CENTS
        reason = self.observe(minute, o + shift)
        if reason:
            return reason
        # The sequence inside an M1 bar is unknown. Give the stop priority
        # and count no favorable move beyond the actual exit.
        worst, best = (low, high) if self.side == 1 else (high + shift, low + shift)
        if self.side * (worst - self.stop) <= 0:
            return self.observe(minute, self.stop)
        if self.side * (best - self.target) >= 0:
            return self.observe(minute, self.target)
        self.mfe = max(self.mfe, self.side * (best - self.entry))
        self.quote = close + shift

    def result(self, tid, reason=None):
        points = self.side * (self.quote - self.entry) / 100
        risk = self.side * (self.entry - self.stop) / 100
        held = round((self.ts - self.entry_ts) / 60, 1)
        row = dict(
            trade_uid=f"BBM5_V1-{self.entry_ts}-{tid}",
            sub_strategy="M5 布林带",
            side="LONG" if self.side == 1 else "SHORT",
            lots=0.01,
            pattern=self.pattern,
            entry_ts=self.entry_ts,
            entry_time_utc2=base._fmt_ts(self.entry_ts, base.TZ2),
            entry_time_bj=base._fmt_ts(self.entry_ts, base.BJ),
            entry_price=self.entry / 100,
            initial_stop_price=self.stop / 100,
            target_price=self.target / 100,
            mfe_points=self.mfe / 100,
            mfe_usd=self.mfe / 100,
        )
        if reason:
            return dict(
                row,
                id=tid,
                exit_ts=self.ts,
                exit_time_utc2=base._fmt_ts(self.ts, base.TZ2),
                exit_time_bj=base._fmt_ts(self.ts, base.BJ),
                exit_price=self.quote / 100,
                points=points,
                pnl_usd=points,
                holding_min=held,
                reason=reason,
                initial_stop_points=risk,
                initial_stop_usd=risk,
            )
        return dict(
            row,
            qty_oz=1,
            current_exit_quote=self.quote / 100,
            current_stop_price=self.stop / 100,
            floating_points=points,
            floating_pnl_usd=points,
            holding_minutes=held,
            expires_ts=self.expires_ts,
            trail_active=False,
            locked_points=-risk,
            locked_profit_usd=-risk,
            act_points=None,
        )


def run(minutes, prices, plans, *, ticks=None, offsets=None, checkpoint=None):
    """Execute confirmed plans once, at the matching Bid open or recorded tick.

    Pass the full UTC minute index on resume. Only ticks, offsets and plans from
    the previous open minute onward are required. Never carry a missed entry.
    """
    live = prices is None
    if live != (ticks is not None):
        raise ValueError("Provide either historical Bid OHLC or observed Bid/Ask ticks")
    offsets = offsets or {}
    n = len(minutes)
    if not n:
        raise ValueError("At least one minute is required")
    curve = np.empty(n, dtype=np.int64)
    balance_curve = np.empty(n, dtype=np.int64)
    begin = blocked = 0
    first_block = pos = None
    balance = base.INITIAL_BALANCE_CENTS
    trades = []
    if checkpoint:
        begin = len(checkpoint["curve"])
        if begin >= n or checkpoint["resume"] != (live, int(minutes[begin])):
            raise ValueError("Missing matching open minute after saved paper state")
        curve[:begin] = checkpoint["curve"]
        balance_curve[:begin] = checkpoint["balance_curve"]
        trades = list(checkpoint["trades"])
        blocked, first_block = checkpoint["margin"]
        balance, saved = checkpoint["state"]
        pos = replace(saved) if saved else None

    for i in range(begin, n):
        minute = int(minutes[i])
        if checkpoint is not None and i == n - 1:
            # The final minute may still change. Never mutate its starting state.
            checkpoint.update(
                resume=(live, minute),
                curve=curve[:i],
                balance_curve=balance_curve[:i],
                trades=tuple(trades),
                margin=(blocked, first_block),
                state=(balance, replace(pos) if pos else None),
            )

        group = ticks.get(minute, ()) if live else ()
        start = 0
        # Test for entry before any exit. A carried position consumes this
        # minute's signal even when it exits before the recorded offset.
        if pos is None and (plan := plans.get(minute)):
            start = offsets.get(minute, -1) if live else 0
            if not live or 0 <= start < len(group):
                if live:
                    ts_ms, bid, ask = map(int, group[start])
                    ts = ts_ms // 1000
                else:
                    ts, bid = minute, int(prices[i, 0])
                    ask = bid + base.REPLAY_COST_CENTS
                side = int(plan["side"])
                stop, target = int(plan["stop"]), int(plan["target"])
                entry = ask if side == 1 else bid
                # Both entry and immediate liquidation must be strictly inside.
                if (side == 1 and stop < bid <= ask < target) or (
                    side == -1 and target < bid <= ask < stop
                ):
                    if (balance - (ask - bid)) * 500 >= entry:
                        pos = _Position(
                            side,
                            entry,
                            ts,
                            minute + 3600,
                            stop,
                            target,
                            plan["pattern"],
                        )
                    else:
                        blocked += 1
                        if first_block is None:
                            first_block = base._fmt_ts(minute, base.BJ)

        floating = 0
        if pos:
            reason = None
            if live:
                for j in range(start, len(group)):
                    ts_ms, bid, ask = group[j]
                    quote = bid if pos.side == 1 else ask
                    reason = pos.observe(int(ts_ms) // 1000, int(quote))
                    if reason:
                        break
            else:
                reason = pos.replay(minute, prices[i])
            floating = pos.side * (pos.quote - pos.entry)
            if reason:
                trades.append(pos.result(len(trades) + 1, reason))
                balance += floating
                floating = 0
                pos = None

        balance_curve[i] = balance
        curve[i] = balance + floating

    # One ounce throughout: equity change in cents equals cumulative centipoints.
    points = curve - base.INITIAL_BALANCE_CENTS
    peaks = np.maximum.accumulate(np.maximum(curve, base.INITIAL_BALANCE_CENTS))
    drawdowns = peaks - curve
    metrics = base._compute_metrics(
        minutes,
        curve,
        balance,
        int(points[-1]),
        int(drawdowns.max()) / 100,
        trades,
        float(np.max(drawdowns / peaks)) * 100,
        day_offset=8 * 3600,
    )
    metrics.update(margin_skips=blocked, first_margin_skip_bj=first_block)
    return dict(
        curve=curve,
        balance_curve=balance_curve,
        points_curve=points,
        trades=trades,
        position=pos.result(len(trades) + 1) if pos else None,
        metrics=metrics,
        risk_state=dict(
            planned_next_lots=0.01,
            planned_next_sl_points=None,
            planned_next_sl_usd=None,
            trail_activation_points=None,
            current_trail_pullback_points=None,
            lock_activation_points=None,
            lock_points=None,
            trail_rule_short="固定形态止损和轨道止盈，信号确认 60 分钟后首价平仓",
            day_consec_losses=0,
            breaker_limit=None,
            daily_breaker_active=False,
            cooldown_remaining_min=0.0,
        ),
    )
