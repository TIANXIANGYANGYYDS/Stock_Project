"""XAUUSD BBM5_V1. All indices refer to *closed* MT4 Bid bars."""

from datetime import datetime, timezone

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from app.services import xauusd_live_service as base

SID = "BBM5_V1"
PERIOD = 20
LAST_ENTRY = (22 * 60 + 50) * 60  # Leave 60 min to exit and a 10 min buffer.
META = {
    "id": SID,
    "name": "M5 布林带 · 日内短线",
    "short_name": "M5 布林带",
    "badge": "研究模拟",
    "mode": "BI",
    "mode_label": "多空双向",
    "params_tag": "M5 · 收盘价均线 20 · ±2σ · MT4 日内高低点",
    "summary": "只在 M5 收盘后判断。用当时已知的日内高低点、布林带位置和后续 K 线确认形态。独立模拟，未连接下单。",
    "rules": [
        "取最近 20 根 M5 收盘价的均值和上下 2 倍总体标准差。按 MT4 表盘日期重置当日开盘价和累计高低点，形态不跨交易日或断档。",
        "外轨反转要求上探日内区间顶部 25% 或下探底部 25%。两次上影线触及上轨，间隔最多 12 根，影线各占振幅至少 25%，两次均收回轨内，随后一根阴线收破前低，做空看中轨。下影线反向做多。",
        "外轨附近十字星的实体不超过振幅 20%，极值距外轨不超过带宽 10%，收在轨内。下一根阳线收破十字星高点做多看中轨，做空反向。",
        "双影线试探外轨后 3 根内，若有实体同向穿越中轨并收破前一根极值，目标改看对侧外轨。已有持仓不加仓、不改目标。",
        "中轨近 3 根变动不超过带宽 10%，出现触及中轨的十字星，随后 4 根内首次向上收破十字星高点，站上中轨、日开盘和日内区间中点，做多看上轨。做空反向。",
        "确认时固定目标轨，止损放在最近形态至确认 K 线的极值外 5% 带宽。以确认时的 Bid 收盘价筛选，目标距离至少 0.90 点且不低于止损距离的一半，实际模拟成交价可能偏离。",
        "单仓 0.01 手。MT4 表盘 22:50 后不再开仓。确认 60 分钟后按首个可用价退出，遇休市或断流可能推迟。",
        "历史按下一分钟 Bid 开盘撮合，往返成本 0.30 点，M1 内止损止盈同触先算止损。实时仅用判断后同一分钟的实际双边报价模拟，未成交不追单。",
    ],
}


def _lag(values, bars=1):
    """Shift without wrapping observations from the end of the sample."""
    return np.concatenate((np.repeat(values[0], bars), values[:-bars]))


def _bands_and_session(m5):
    close = m5["close"]
    if len(close) < PERIOD:
        raise LookupError("等待 20 根已收盘 M5")
    windows = sliding_window_view(close, PERIOD)
    mid = np.pad(windows.mean(axis=1), (PERIOD - 1, 0), constant_values=np.nan)
    dev = np.pad(windows.std(axis=1), (PERIOD - 1, 0), constant_values=np.nan)
    days = m5["wall"] // 86400
    opening, high, low = (np.empty(len(close)) for _ in range(3))
    bounds = np.r_[0, np.flatnonzero(np.diff(days)) + 1, len(close)]
    for start, stop in zip(bounds[:-1], bounds[1:]):
        sl = slice(start, stop)
        opening[sl] = m5["open"][start]
        high[sl] = np.maximum.accumulate(m5["high"][sl])
        low[sl] = np.minimum.accumulate(m5["low"][sl])
    return dict(
        m5,
        bb_middle=mid,
        bb_upper=mid + 2 * dev,
        bb_lower=mid - 2 * dev,
        day_high=high,
        day_low=low,
        day_open=opening,
    )


def analyze(m5):
    """Return chart values, plans keyed by close time, and a last-bar explanation.

    Mirroring the price axis makes upper-band shorts and lower-band longs
    identical tests. A setup must predate its confirming close.
    """
    ind = _bands_and_session(m5)
    o, h, lo, c = (ind[k] for k in ("open", "high", "low", "close"))
    mid, upper, lower = (ind[k] for k in ("bb_middle", "bb_upper", "bb_lower"))
    high, low, opening = (ind[k] for k in ("day_high", "day_low", "day_open"))
    center = (high + low) / 2
    width = upper - lower
    days = ind["wall"] // 86400
    i = np.arange(len(c))
    reset = (days != _lag(days)) | (ind["start"] != _lag(ind["end"]))
    run_start = np.maximum.accumulate(np.where(reset, i, 0))
    # Do not classify the first, possibly partial, day of the supplied series.
    ready = (days != days[0]) & (width > 0) & (high > low)
    doji = (h > lo) & (np.abs(c - o) <= 0.20 * (h - lo) + 1e-9)
    flat = (i - run_start >= 3) & (np.abs(mid - _lag(mid, 3)) <= 0.10 * width)
    within_hours = ind["wall"] % 86400 + 300 <= LAST_ENTRY
    plans = {}
    setups = confirmed = enough_room = False
    for side in (1, -1):
        buy = side == 1
        op, close, middle = side * o, side * c, side * mid
        top, bottom = (h, lo) if buy else (-lo, -h)
        rail, far = (lower, upper) if buy else (-upper, -lower)
        floor = low if buy else -high
        extreme = bottom <= floor + 0.25 * (high - low)
        inside = (close >= rail) & (close < middle)
        wick = (
            ready
            & (bottom <= rail)
            & (h > lo)
            & (np.minimum(op, close) - bottom >= 0.25 * (h - lo) - 1e-9)
        )

        def paired(mask):
            earlier = np.maximum.accumulate(np.where(mask, i, -100))
            return mask & extreme & (_lag(earlier) >= np.maximum(run_start, i - 12))

        pair = paired(wick)
        rejection = paired(wick & inside)
        outer = (
            ready & extreme & doji & inside & (np.abs(bottom - rail) <= 0.10 * width)
        )
        pivot = ready & flat & doji & (bottom <= middle) & (top >= middle)
        turn = ready & (close > op) & (close > _lag(top))
        crossed = (op <= middle) & (close > middle) & (_lag(close) <= _lag(middle))
        bias = (close > side * center) & (close > side * opening)
        # Only the most recent same-type setup may be confirmed. Never chase
        # a pivot after its first closing breakout, even if the bias changes.
        recent = np.maximum.accumulate(np.where(pair, i, -100))
        cross = turn & crossed & (_lag(recent) >= np.maximum(run_start, i - 3))
        last_pivot = _lag(np.maximum.accumulate(np.where(pivot, i, -100)))
        pivot_idx = np.maximum(last_pivot, 0)
        broke = (close > top[pivot_idx]) & (last_pivot >= np.maximum(run_start, i - 4))
        prior_break = _lag(np.maximum.accumulate(np.where(broke, i, -100)))
        hold = (
            ready
            & broke
            & (prior_break <= last_pivot)
            & (close > op)
            & (close > middle)
            & bias
        )
        back = turn & (i > run_start) & (close < middle)
        cases = (
            (cross, _lag(recent), far, "探低收复中轨" if buy else "冲高跌破中轨"),
            (
                back & _lag(rejection),
                i - 1,
                middle,
                "双下影反弹" if buy else "双上影回落",
            ),
            (
                back & _lag(outer),
                i - 1,
                middle,
                "下轨十字企稳" if buy else "上轨十字回落",
            ),
            (hold, last_pivot, far, "中轨十字企稳" if buy else "中轨十字遇阻"),
        )
        setups |= bool((pair | outer | pivot)[-1])
        for mask, start, target, name in cases:
            confirmed |= bool(mask[-1])
            for j in np.flatnonzero(mask):
                ts = int(ind["end"][j])
                if ts in plans:
                    continue
                stop = bottom[start[j] : j + 1].min() - 0.05 * width[j]
                reward, risk = target[j] - close[j], close[j] - stop
                if reward >= max(0.90, risk / 2) and risk > 0:
                    enough_room |= bool(j == len(c) - 1)
                    if not within_hours[j]:
                        continue
                    plans[ts] = dict(
                        side=side,
                        stop=round(side * stop * 100),
                        target=round(side * target[j] * 100),
                        pattern=name,
                    )

    last = int(ind["end"][-1])
    plan = plans.get(last)
    trend = (
        "偏多"
        if c[-1] > max(opening[-1], center[-1])
        else "偏空"
        if c[-1] < min(opening[-1], center[-1])
        else "震荡"
    )
    location = np.clip((c[-1] - low[-1]) / max(high[-1] - low[-1], 0.01), 0, 1)
    allowed = bool(within_hours[-1])
    view = dict(
        **{
            k.removeprefix("bb_"): round(float(ind[k][-1]), 2)
            for k in (
                "bb_upper",
                "bb_middle",
                "bb_lower",
                "day_open",
                "day_high",
                "day_low",
                "close",
            )
        },
        day=datetime.fromtimestamp(int(ind["wall"][-1]), timezone.utc)
        .date()
        .isoformat(),
        trend=trend,
        pattern=plan["pattern"]
        if plan
        else "临近休市，暂停新开仓"
        if not allowed
        else ("等待形态确认" if setups else "暂无入场信号"),
        signal=("LONG" if plan["side"] == 1 else "SHORT") if plan else "FLAT",
        as_of_bj=base._fmt_ts(last, base.BJ),
        stop=plan["stop"] / 100 if plan else None,
        target=plan["target"] / 100 if plan else None,
        checks=[
            dict(
                name="日内位置",
                detail=f"自低点起 {location:.0%} · 日内中点 {center[-1]:.2f}",
                passed=bool(ready[-1]),
            ),
            dict(
                name="中轨走势",
                detail="近三根走平" if flat[-1] else "近三根未走平",
                passed=bool(flat[-1]),
            ),
            dict(
                name="K 线确认",
                detail="已确认" if confirmed else "等待后续收盘确认",
                passed=confirmed,
            ),
            dict(
                name="目标空间",
                detail="符合距离要求"
                if enough_room
                else "空间不足"
                if confirmed
                else "等待形态",
                passed=enough_room,
            ),
            dict(
                name="开仓时段",
                detail="MT4 表盘最晚 22:50 确认入场",
                passed=allowed,
            ),
        ],
    )
    return ind, dict(plans=plans, view=view)
