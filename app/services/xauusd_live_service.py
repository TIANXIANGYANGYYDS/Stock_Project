"""W351582 • Closed Bid signals, historical replay and read-only quote simulation.

An entry is tested only when M1/M5/M15 Q and M1 DIF first agree.
M30/H1/H4 then confirm the direction. A fresh M30 reversal may always exit.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from app.quant.research.factors import FactorBar, _atr, _true_ranges


UTC = timezone.utc
TZ2 = timezone(timedelta(hours=2))
BJ = timezone(timedelta(hours=8))

PERIODS = (60, 300, 900, 1800, 3600, 14400)
TF_MAP = {'1m': 60, '3m': 180, '1d': 86400, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '4h': 14400}
TF_LABELS = {60: '1m', 300: '5m', 900: '15m', 1800: '30m', 3600: '1h', 14400: '4h'}

PERIOD_PRESETS: dict[str, dict[str, Any]] = {
    'full_history': {'label': '全段回放 · 2025.07 起', 'anchor_utc2': (2025, 7, 1)},
    'dec_replay': {'label': '12 月回放', 'anchor_utc2': (2026, 12, 1)},
    'ec02_native': {'label': 'Live02 原生验证'},
    'dec_live': {'label': 'Live02 双边报价模拟'},
    'nov_valid': {'label': '2026.11 起回放', 'anchor_utc2': (2026, 11, 1)},
    'oct_oos': {'label': '2026.10 起回放', 'anchor_utc2': (2026, 10, 1)},
    'h2_2026': {'label': '2026.07 起回放', 'anchor_utc2': (2026, 7, 1)},
}

SIZING_SPECS: dict[str, dict[str, Any]] = {
    'lot001': {'qty_oz': 1, 'lots': 0.01, 'usd_per_point': 1.0, 'label': '固定 0.01 手 (1盎司 · 1点=$1)'},
}

PRIMARY_STRATEGY_ID = 'W351582'
Q_PERIOD = 200
ATR_PERIOD = 30
Q_MULT = 1.2
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 20, 100, 30
ENTRY_PERIODS = (60, 300, 900)
FILTER_PERIODS = (1800, 3600, 14400)
Q_LABELS = {60: 'M1', 300: 'M5', 900: 'M15', 1800: 'M30', 3600: 'H1', 14400: 'H4'}

REPLAY_PERIODS = frozenset(PERIOD_PRESETS) - {'dec_live'}
REPLAY_COST_CENTS = 30  # Research assumption only, never a quote or a stored Ask.
INITIAL_BALANCE_CENTS = 100000  # $1,000.00

STRATEGY_META: dict[str, dict[str, Any]] = {
    PRIMARY_STRATEGY_ID: {
        'id': PRIMARY_STRATEGY_ID,
        'name': 'W351582 · 全周期 Q 共振',
        'short_name': 'W351582 · 全周期 Q',
        'badge': 'EC 只读模拟',
        'mode': 'BI',
        'mode_label': '多空双向',
        'params_tag': 'Q-Trend(200, OHLC4, ATR30, 1.2) · M1 MACD(20,100,30)',
        'summary': '仅按已收盘的 Bid 行情判断。长期回放包含 Exness Bid，原生验证和实时模拟只用 Live02。回放每次往返计入 0.30 点成本，实时模拟按观测的 Bid 和 Ask 计价。',
        'rules': [
            '六个周期均以开、高、低、收四价均值计算 Q-Trend，周期 200，ATR30 倍数 1.2。M1 MACD(20,100,30) 只取 DIF 正负方向。',
            'M1、M5、M15 的 Q 和 M1 DIF 首次同向时，检查 M30、H1、H4 的 Q 是否也同向。若未通过，本段共振不追入。平仓后也须等新共振，无额外冷却。',
            '固定 0.01 手，单仓双向。初始止损为 3 倍 M5 Wilder ATR30，最少 6 点，最多 18 点。',
            '最高浮盈达到 12 点时将保护线移至盈利 2 点。达到 18 点后，从最高浮盈回撤 2 倍 M5 Wilder ATR30 追踪止盈。保护线只收紧。',
            '已收盘的 M30 出现新的反向 Q 信号时平仓，无需其他周期确认。',
        ],
        'spec': {
            'mode': 0,
            'q_seconds': ENTRY_PERIODS,
            'macd_seconds': 60,
            'exit_seconds': 1800,
            'filter_seconds': FILTER_PERIODS,
            'sl_atr_mult': 3.0,
            'sl_min_c': 600,
            'sl_max_c': 1800,
            'mid_act_c': 1200,
            'mid_lock_c': 200,
            'act_points_c': 1800,
            'trail_atr_mult': 2.0,
            'trail_atr_tf': 0,  # M5 Wilder ATR column
        },
    },
}

REASON_LABELS = {
    0: '初始ATR点数止损(跳空首价)',
    2: 'M30 Q 反向信号',
    4: '初始ATR点数止损(触价)',
    6: 'ATR动态点数回撤止盈(首价)',
    7: 'ATR动态点数回撤止盈(触价)',
    8: '保护线锁盈+2点(首价)',
    9: '保护线锁盈+2点(触价)',
}


def _normalize_sizing(sizing: str) -> str:
    if sizing not in SIZING_SPECS:
        raise ValueError(f'sizing 仅支持 {", ".join(SIZING_SPECS.keys())}')
    return sizing


def _fmt_ts(ts: int, tz: timezone) -> str:
    return datetime.fromtimestamp(int(ts), tz).strftime('%Y-%m-%d %H:%M')


def _build_forming_bar(
    times: np.ndarray,
    ohlc: np.ndarray,
    seconds: int,
    last_completed_end: int,
    last_q_state: str,
    live_ticks: list[tuple[int, int, int]] | None = None,
) -> dict[str, Any] | None:
    """Aggregate any 1m bars + live second-level ticks in the currently in-progress bucket."""
    if len(times) == 0:
        return None
    offset = 0
    latest_ts = int(times[-1])
    if live_ticks:
        latest_ts = max(latest_ts, int(live_ticks[-1][0] // 1000))
    if seconds == 14400:
        offset = -last_completed_end % seconds
    cur_bucket_start = ((latest_ts + offset) // seconds) * seconds - offset
    if cur_bucket_start < last_completed_end:
        return None
    idx = np.searchsorted(times, cur_bucket_start, side='left')
    seg = ohlc[idx:] if idx < len(times) else np.zeros((0, 4), dtype=np.float64)
    tick_bids = [
        bc / 100.0
        for ts_ms, bc, ac in (live_ticks or [])
        if (ts_ms // 1000) >= cur_bucket_start and (ts_ms // 1000) >= (int(times[-1]) + 60)
    ]
    if len(seg) == 0 and not tick_bids:
        return None
    if len(seg) > 0:
        o = float(seg[0, 0])
        h = float(seg[:, 1].max())
        low = float(seg[:, 2].min())
        c = float(seg[-1, 3])
        mcnt = int(len(seg))
        if tick_bids:
            h = max(h, max(tick_bids))
            low = min(low, min(tick_bids))
            c = tick_bids[-1]
    else:
        o = tick_bids[0]
        h = max(tick_bids)
        low = min(tick_bids)
        c = tick_bids[-1]
        mcnt = 0
    return {
        'time': int(cur_bucket_start),
        'open': round(o, 2),
        'high': round(h, 2),
        'low': round(low, 2),
        'close': round(c, 2),
        'q_state': last_q_state,
        'is_forming': True,
        'source': 'EC02',
        'minute_count': mcnt,
        'tick_count': len(tick_bids),
    }


def _calc_qtrend_and_macd(
    bars: dict[str, np.ndarray],
    period: int = Q_PERIOD,
    atr_period: int = ATR_PERIOD,
    mult: float = Q_MULT,
    macd_fast: int = MACD_FAST,
    macd_slow: int = MACD_SLOW,
    macd_sig: int = MACD_SIGNAL,
) -> dict[str, np.ndarray]:
    o, h, low, c = bars['open'], bars['high'], bars['low'], bars['close']
    n = len(c)
    prev_c = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - low, np.maximum(np.abs(h - prev_c), np.abs(low - prev_c)))
    tr[0] = h[0] - low[0]
    atr = np.full(n, np.nan, dtype=np.float64)
    if n >= atr_period:
        atr[atr_period - 1] = float(tr[:atr_period].mean())
        alpha = 1.0 / atr_period
        for i in range(atr_period, n):
            atr[i] = alpha * tr[i] + (1.0 - alpha) * atr[i - 1]

    sources = (o + h + low + c) * 0.25
    state = np.zeros(n, dtype=np.int8)
    signal = np.zeros(n, dtype=np.int8)
    m_arr = np.full(n, np.nan, dtype=np.float64)
    upper_arr = np.full(n, np.nan, dtype=np.float64)
    lower_arr = np.full(n, np.nan, dtype=np.float64)
    last_m: float | None = None
    last_state = 0

    for i in range(n):
        src = float(sources[i])
        if i > period:
            before = last_m if last_m is not None else src
        else:
            win = sources[max(0, i - period + 1):i + 1]
            before = 0.5 * (float(win.max()) + float(win.min()))
        eps = mult * float(atr[i - 1]) if i > 0 and not math.isnan(atr[i - 1]) else None
        up = eps is not None and src > before + eps
        down = eps is not None and src < before - eps
        if (up or down) and last_m is not None and before != last_m:
            m = before
        elif up and eps is not None:
            m = before + eps
        elif down and eps is not None:
            m = before - eps
        else:
            m = last_m if last_m is not None else before
        cur_state = 1 if up else (-1 if down else last_state)
        sig = 1 if (up and last_state != 0 and last_state != 1) else (-1 if (down and last_state != 0 and last_state != -1) else 0)
        state[i] = cur_state
        signal[i] = sig
        m_arr[i] = m
        if eps is not None:
            upper_arr[i] = m + eps
            lower_arr[i] = m - eps
        last_m = m
        last_state = cur_state

    fast = np.empty(n, dtype=np.float64)
    slow = np.empty(n, dtype=np.float64)
    dif = np.empty(n, dtype=np.float64)
    dea = np.empty(n, dtype=np.float64)
    af, as_, ad = 2.0 / (macd_fast + 1.0), 2.0 / (macd_slow + 1.0), 2.0 / (macd_sig + 1.0)
    if n > 0:
        fast[0] = slow[0] = c[0]
        dif[0] = 0.0
        dea[0] = 0.0
        for i in range(1, n):
            fast[i] = fast[i - 1] + af * (c[i] - fast[i - 1])
            slow[i] = slow[i - 1] + as_ * (c[i] - slow[i - 1])
            dif[i] = fast[i] - slow[i]
            dea[i] = dea[i - 1] + ad * (dif[i] - dea[i - 1])

    return {
        **bars,
        'state': state,
        'signal': signal,
        'dif': dif,
        'dea': dea,
        'atr': atr,
        'm': m_arr,
        'upper': upper_arr,
        'lower': lower_arr,
    }


def _calc_regime_cols(v: dict[str, np.ndarray], seconds: int) -> dict[str, np.ndarray]:
    # Protective stops use Wilder's seed TR[1:31], distinct from Q's TR[0:30].
    cols = {k: v[k] for k in ('start', 'end', 'open', 'high', 'low', 'close')}
    if 'state' in v:
        cols['Q'] = v['state']
    if seconds in (300, 900):
        bars = [
            FactorBar(str(int(t)), float(h), float(low), float(c), 0)
            for t, h, low, c in zip(v['end'], v['high'], v['low'], v['close'])
        ]
        cols['atr'] = np.asarray(_atr(bars, ATR_PERIOD, _true_ranges(bars)), dtype=float)
    return cols


def _closed_values(
    indicators: dict[int, dict[str, np.ndarray]], sec: int, key: str, times: np.ndarray
) -> np.ndarray:
    """Return zero before the first completed bar, never a future direction."""
    series = indicators.get(sec)
    if series is None or not len(series['end']):
        return np.zeros(len(times), dtype=np.float64 if key == 'dif' else np.int8)
    idx = np.searchsorted(series['end'], times, side='right') - 1
    return np.where(idx >= 0, series[key][idx], 0)


def _entry_directions(
    indicators: dict[int, dict[str, np.ndarray]], spec: dict[str, Any], times: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Separate small-period continuity from the one-time large-period check."""
    dif = _closed_values(indicators, spec['macd_seconds'], 'dif', times)
    direction = np.where(dif > 0, 1, np.where(dif < 0, -1, 0)).astype(np.int8)
    for sec in spec['q_seconds']:
        direction[_closed_values(indicators, sec, 'state', times) != direction] = 0
    first = np.zeros_like(direction)
    first[1:] = np.where(direction[1:] != direction[:-1], direction[1:], 0)
    return direction, first


def _build_strategy_events(
    indicators: dict[int, dict[str, np.ndarray]],
    native: dict[int, dict[str, np.ndarray]],
    spec: dict[str, Any],
    w_start: int,
    w_end: int,
) -> tuple[np.ndarray, np.ndarray]:
    # The first boundary seeds the previous episode, including across a replay cut.
    parts = [np.array([w_start], dtype=np.int64)]
    for sec in PERIODS:
        if sec in indicators:
            ends = indicators[sec]['end']
            left, right = np.searchsorted(ends, (w_start, w_end))
            parts.append(ends[left:right])
    timeline = np.unique(np.concatenate(parts))
    _, entry = _entry_directions(indicators, spec, timeline)
    ex = indicators[spec['exit_seconds']]
    reverse = np.zeros_like(entry)
    if len(ex['end']):
        ix = np.searchsorted(ex['end'], timeline, side='right') - 1
        fresh = (ix >= 0) & (ex['end'][ix] == timeline) & (timeline > w_start)
        reverse[fresh] = ex['signal'][ix[fresh]]

    keep = (entry != 0) | (reverse != 0)
    times, entry = timeline[keep], entry[keep]
    events = np.column_stack((times, entry, reverse[keep], entry != 0)).astype(np.int64)
    gate = entry != 0
    for sec in spec['filter_seconds']:
        gate &= _closed_values(indicators, sec, 'state', times) == entry
    # Exit-only events survive a failed entry gate.
    return events, gate


def _run_pure_points_paper_engine(
    times: np.ndarray,
    ohlc_cents: np.ndarray,
    features: np.ndarray,
    events: np.ndarray,
    execution: np.ndarray,
    gate: np.ndarray,
    spec: dict[str, Any],
    qty_oz: int,
    sub_code: str = '',
    sub_name: str = '',
    minute_ticks: dict[int, list[tuple[int, int, int]]] | None = None,
    bid_ask_only: bool = True,
    checkpoint: dict[str, Any] | None = None,
    event_offsets: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Strictly causal 1-minute pure-gold-points execution engine."""
    if not bid_ask_only and minute_ticks:
        raise ValueError("Historical Bid replay cannot consume live ticks")
    n = len(times)
    curve = np.empty(n, dtype=np.int64)
    balance_curve = np.empty(n, dtype=np.int64)
    points_curve = np.empty(n, dtype=np.int64)
    trades: list[dict[str, Any]] = []

    mode = int(spec['mode'])
    sl_mult = float(spec['sl_atr_mult'])
    sl_min_c = int(spec['sl_min_c'])
    sl_max_c = int(spec['sl_max_c'])
    mid_act_c = int(spec.get('mid_act_c', 0))
    mid_lock_c = int(spec.get('mid_lock_c', -999999))
    act_c = int(spec['act_points_c'])
    trail_mult = float(spec['trail_atr_mult'])
    trail_tf = int(spec['trail_atr_tf'])

    balance = INITIAL_BALANCE_CENTS
    peak_eq = INITIAL_BALANCE_CENTS
    dd_max = 0.0

    cum_pts_c = 0
    peak_pts_c = 0
    dd_pts_c = 0

    side = 0
    entry = 0
    filled_entry_ts = 0
    sl0 = 0
    stop_profit = 0
    mfe = 0
    trail_active = False

    blocked = 0
    first_block = None
    cursor = 0
    n_events = len(events)
    # Reuse the fully replayed minutes only. Every new quote reruns the open
    # minute, in source sequence, so the last tick never gets applied twice.
    begin = 0
    if checkpoint:
        begin = len(checkpoint['curve'])
        if begin >= n:
            raise ValueError('Missing live minute after saved paper state')
        curve[:begin] = checkpoint['curve']
        balance_curve[:begin] = checkpoint['balance_curve']
        points_curve[:begin] = checkpoint['points_curve']
        trades = list(checkpoint['trades'])
        blocked, first_block = checkpoint["margin"]
        (balance, peak_eq, dd_max, cum_pts_c, peak_pts_c, dd_pts_c, side, entry,
         filled_entry_ts, sl0, stop_profit, mfe, trail_active) = checkpoint['state']
        cursor = int(np.searchsorted(execution, begin))

    def _fill_time(i: int, last: bool = False) -> int:
        ts = int(times[i])
        if bid_ask_only and minute_ticks and ts in minute_ticks:
            offset = (event_offsets or {}).get(ts, 0)
            return int(minute_ticks[ts][-1 if last else offset][0] // 1000)
        return ts

    def _close_trade(exit_idx: int, fill_price: int, reason_code: int, ts_ms: int | None = None) -> None:
        nonlocal balance, cum_pts_c, side
        pts_c = side * (fill_price - entry)
        pnl_c = pts_c * qty_oz
        cum_pts_c += pts_c
        balance += pnl_c
        exit_ts = int(ts_ms // 1000) if bid_ask_only and ts_ms is not None else _fill_time(exit_idx)
        entry_ts = filled_entry_ts
        hold_min = round((exit_ts - entry_ts) / 60.0, 1)
        tid = len(trades) + 1
        sl_pts = round(sl0 / 100.0, 2)
        mfe_pts = round(mfe / 100.0, 2)
        trades.append({
            'id': tid,
            'trade_uid': f'{sub_code}-{entry_ts}-{tid}',
            'sub_strategy': sub_name,
            'side': 'LONG' if side == 1 else 'SHORT',
            'lots': round(qty_oz / 100.0, 2),
            'entry_ts': entry_ts,
            'exit_ts': exit_ts,
            'entry_time_utc2': _fmt_ts(entry_ts, TZ2),
            'entry_time_bj': _fmt_ts(entry_ts, BJ),
            'exit_time_utc2': _fmt_ts(exit_ts, TZ2),
            'exit_time_bj': _fmt_ts(exit_ts, BJ),
            'entry_price': round(entry / 100.0, 2),
            'exit_price': round(fill_price / 100.0, 2),
            'initial_stop_price': round((entry - side * sl0) / 100.0, 2),
            'points': round(pts_c / 100.0, 2),
            'pnl_usd': round(pnl_c / 100.0, 2),
            'holding_min': hold_min,
            'reason': REASON_LABELS.get(reason_code, '平仓'),
            'initial_stop_points': sl_pts,
            'mfe_points': mfe_pts,
            'initial_stop_usd': round(sl_pts * qty_oz, 2),
            'mfe_usd': round(mfe_pts * qty_oz, 2),
        })
        side = 0

    def _protect_ticks(i: int, ticks_here: list[tuple[int, int, int]]) -> None:
        nonlocal mfe, stop_profit, trail_active
        trail_dist_c = int(math.ceil(trail_mult * float(features[i, trail_tf])))
        for _ts_ms, bid_c, ask_c in ticks_here:
            exit_q = bid_c if side == 1 else ask_c
            t_prof = side * (exit_q - entry)
            if t_prof <= stop_profit:
                r_code = 4 if stop_profit == -sl0 else (7 if trail_active else 9)
                _close_trade(i, exit_q, r_code, _ts_ms)
                break
            if t_prof > mfe:
                mfe = t_prof
            if mid_act_c > 0 and mfe >= mid_act_c and mid_lock_c > stop_profit:
                stop_profit = mid_lock_c
            if mfe >= act_c:
                trail_active = True
            if trail_active:
                cand = mfe - trail_dist_c
                if cand > stop_profit:
                    stop_profit = cand

    for i in range(begin, n):
        if checkpoint is not None and i == n - 1:
            checkpoint.update(
                curve=curve[:i], balance_curve=balance_curve[:i], points_curve=points_curve[:i],
                margin=(blocked, first_block), trades=tuple(trades), state=(balance, peak_eq, dd_max, cum_pts_c,
                peak_pts_c, dd_pts_c, side, entry, filled_entry_ts, sl0, stop_profit, mfe, trail_active),
            )
        o = int(ohlc_cents[i, 0])
        h = int(ohlc_cents[i, 1])
        low = int(ohlc_cents[i, 2])
        c = int(ohlc_cents[i, 3])

        ticks_here = minute_ticks.get(int(times[i])) if minute_ticks else None
        if bid_ask_only:
            if not ticks_here and side == 0 and not n_events:
                # No quotes yet. Populate a flat paper account without synthetic prices.
                curve[i] = balance_curve[i] = balance
                points_curve[i] = 0
                continue
            if not ticks_here:
                raise ValueError("EC02 execution requires observed Bid/Ask")
            offset = event_offsets.get(int(times[i]), 0) if event_offsets else 0
            if offset:
                if side != 0:
                    _protect_ticks(i, ticks_here[:offset])
                ticks_here = ticks_here[offset:]
            _, bid_open, ask_open = ticks_here[0]
            _, bid_close, ask_close = ticks_here[-1]
        else:
            bid_open, ask_open = o, o + REPLAY_COST_CENTS
            bid_close, ask_close = c, c + REPLAY_COST_CENTS

        # 1. Bar-open protective check
        if side != 0:
            quote = bid_open if side == 1 else ask_open
            profit = side * (quote - entry)
            if profit > mfe:
                mfe = profit
            if profit <= stop_profit:
                r_code = 0 if stop_profit == -sl0 else (6 if trail_active else 8)
                _close_trade(i, quote, r_code)

        # 2. Completed-bar signal events at bar open
        while cursor < n_events and int(execution[cursor]) <= i:
            eside = int(events[cursor, 1])
            close_side = int(events[cursor, 2])
            allowed = (int(events[cursor, 3]) != 0) and bool(gate[cursor])

            if side != 0 and close_side != 0 and side != close_side:
                _close_trade(i, bid_open if side == 1 else ask_open, 2)

            if (mode == 0 or mode == eside) and allowed and side == 0:
                quote = ask_open if eside == 1 else bid_open
                raw_sl = int(math.ceil(sl_mult * float(features[i, 0])))
                sl = sl_min_c if raw_sl < sl_min_c else (sl_max_c if raw_sl > sl_max_c else raw_sl)
                if (balance - (ask_open - bid_open) * qty_oz) * 500 >= quote * qty_oz:
                    side = eside
                    entry = quote
                    filled_entry_ts = _fill_time(i)
                    sl0 = sl
                    stop_profit = -sl
                    mfe = 0
                    trail_active = False
                else:
                    blocked += 1
                    if first_block is None:
                        first_block = _fmt_ts(int(times[i]), BJ)
            cursor += 1

        # 3. Intrabar protective check & causal protection update
        # When real second-level Bid/Ask ticks exist for this minute, replay them chronologically!
        if side != 0:
            if ticks_here:
                _protect_ticks(i, ticks_here)
            else:
                adverse = low if side == 1 else h + REPLAY_COST_CENTS
                favorable = h if side == 1 else low + REPLAY_COST_CENTS
                worst = side * (adverse - entry)
                best = side * (favorable - entry)
                if worst <= stop_profit:
                    r_code = 4 if stop_profit == -sl0 else (7 if trail_active else 9)
                    _close_trade(i, entry + side * stop_profit, r_code)
                else:
                    if best > mfe:
                        mfe = best
                    if mid_act_c > 0 and mfe >= mid_act_c and mid_lock_c > stop_profit:
                        stop_profit = mid_lock_c
                    if mfe >= act_c:
                        trail_active = True
                    if trail_active:
                        cand = mfe - int(math.ceil(trail_mult * float(features[i, 6 + trail_tf])))
                        if cand > stop_profit:
                            stop_profit = cand

        # 4. Mark-to-market equity & cumulative gold points
        float_pts_c = side * ((bid_close if side == 1 else ask_close) - entry) if side != 0 else 0
        eq = balance + float_pts_c * qty_oz
        if eq > peak_eq:
            peak_eq = eq
        cur_dd = 1.0 - eq / peak_eq if peak_eq > 0 else 0.0
        if cur_dd > dd_max:
            dd_max = cur_dd

        cur_pts_c = cum_pts_c + float_pts_c
        if cur_pts_c > peak_pts_c:
            peak_pts_c = cur_pts_c
        if peak_pts_c - cur_pts_c > dd_pts_c:
            dd_pts_c = peak_pts_c - cur_pts_c

        curve[i] = eq
        balance_curve[i] = balance
        points_curve[i] = cur_pts_c

    last_t = _fill_time(-1, last=True)
    last_atr5 = float(features[-1, 6])
    last_trail_atr = float(features[-1, 6 + trail_tf])
    raw_next_sl = int(math.ceil(sl_mult * last_atr5))
    planned_sl_c = max(sl_min_c, min(sl_max_c, raw_next_sl))
    planned_trail_c = int(math.ceil(trail_mult * last_trail_atr))

    position = None
    if side != 0:
        cur_exit = bid_close if side == 1 else ask_close
        fl_pts_c = side * (cur_exit - entry)
        fl_pts = round(fl_pts_c / 100.0, 2)
        fl_usd = round((fl_pts_c * qty_oz) / 100.0, 2)
        mfe_pts = round(mfe / 100.0, 2)
        lock_pts = round(stop_profit / 100.0, 2)
        position = {
            'side': 'LONG' if side == 1 else 'SHORT',
            'lots': round(qty_oz / 100.0, 2),
            'qty_oz': int(qty_oz),
            'entry_price': round(entry / 100.0, 2),
            'current_exit_quote': round(cur_exit / 100.0, 2),
            'initial_stop_price': round((entry - side * sl0) / 100.0, 2),
            'current_stop_price': round((entry + side * stop_profit) / 100.0, 2),
            'target_price': None,
            'mfe_points': mfe_pts,
            'floating_points': fl_pts,
            'floating_pnl_usd': fl_usd,
            'entry_ts': filled_entry_ts,
            'entry_time_utc2': _fmt_ts(filled_entry_ts, TZ2),
            'entry_time_bj': _fmt_ts(filled_entry_ts, BJ),
            'holding_minutes': round((last_t - filled_entry_ts) / 60.0, 1),
            'trail_active': bool(trail_active),
            'locked_points': lock_pts,
            'act_points': round(act_c / 100.0, 2),
            'mfe_usd': round(mfe_pts * qty_oz, 2),
            'locked_profit_usd': round(lock_pts * qty_oz, 2),
        }

    planned_sl_pts = round(planned_sl_c / 100.0, 2)
    planned_trail_pts = round(planned_trail_c / 100.0, 2)
    act_pts = round(act_c / 100.0, 2)
    metrics = _compute_metrics(times, curve, balance_curve[-1], points_curve[-1], dd_pts_c / 100.0, trades, dd_max * 100.0)
    return {
        'curve': curve,
        'balance_curve': balance_curve,
        'points_curve': points_curve,
        'trades': trades,
        'position': position,
        'metrics': {**metrics, 'margin_skips': blocked, 'first_margin_skip_bj': first_block},
        'risk_state': {
            'planned_next_sl_points': planned_sl_pts,
            'planned_next_lots': round(qty_oz / 100.0, 2),
            'trail_activation_points': act_pts,
            'current_trail_pullback_points': planned_trail_pts,
            'lock_activation_points': mid_act_c / 100.0,
            'lock_points': mid_lock_c / 100.0,
            'trail_rule_short': f'满{mid_act_c / 100:g}锁+{mid_lock_c / 100:g} · 满{act_pts:g}点回撤{trail_mult:g}×M5 ATR30（{planned_trail_pts:.2f}点）',
            'day_consec_losses': 0,
            'breaker_limit': None,
            'daily_breaker_active': False,
            'cooldown_remaining_min': 0.0,
            'planned_next_sl_usd': round(planned_sl_pts * qty_oz, 2),
        },
    }


def _compute_metrics(
    times: np.ndarray,
    curve: np.ndarray,
    end_balance_cents: int,
    end_points_cents: float,
    max_dd_points: float,
    trades: list[dict[str, Any]],
    dd_pct: float,
    *,
    day_offset: int = 7200,
) -> dict[str, Any]:
    eq = curve.astype(np.float64) / 100.0
    end_eq = float(eq[-1])
    end_bal = end_balance_cents / 100.0
    net_pnl = round(end_eq - 1000.0, 2)
    net_pts = round(end_points_cents / 100.0, 2)
    ret_pct = round(net_pnl / 10.0, 2)

    days = (times + day_offset) // 86400
    day_ends = np.flatnonzero(np.r_[days[1:] != days[:-1], True])
    eod_eq = eq[day_ends]
    n_days = len(eod_eq)
    prev_eq = np.concatenate(([1000.0], eod_eq[:-1]))
    daily_rets = (eod_eq - prev_eq) / np.maximum(1.0, prev_eq)

    sharpe = float(np.mean(daily_rets) / np.std(daily_rets, ddof=1) * math.sqrt(252.0)) if n_days >= 2 and float(np.std(daily_rets, ddof=1)) > 1e-12 else 0.0
    down = np.minimum(daily_rets, 0.0)
    down_std = float(np.sqrt(np.mean(down * down)))
    sortino = float(np.mean(daily_rets) / down_std * math.sqrt(252.0)) if n_days >= 2 and down_std > 1e-12 else 0.0
    years = max(n_days / 252.0, 1.0 / 252.0)
    calmar = (ret_pct / years) / max(1.0, dd_pct)

    nt = len(trades)
    if nt > 0:
        pnls = [t['pnl_usd'] for t in trades]
        pts_list = [t['points'] for t in trades]
        holds = [t['holding_min'] for t in trades]
        wins = [x for x in pnls if x > 0]
        losses = [-x for x in pnls if x < 0]
        wr = round(100.0 * len(wins) / nt, 2)
        gp = sum(wins)
        gl = sum(losses)
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)
        exp_usd = round(sum(pnls) / nt, 2)
        exp_pts = round(sum(pts_list) / nt, 2)
        avg_h = round(sum(holds) / nt, 1)
        med_h = round(float(np.median(holds)), 1)
        max_cl = cur_cl = 0
        for x in pnls:
            if x < 0:
                cur_cl += 1
                max_cl = max(max_cl, cur_cl)
            elif x > 0:
                cur_cl = 0
    else:
        wr = pf = exp_usd = exp_pts = avg_h = med_h = 0.0
        max_cl = 0

    return {
        'initial_capital': 1000.0,
        'balance': round(end_bal, 2),
        'equity': round(end_eq, 2),
        'net_pnl': net_pnl,
        'net_points': net_pts,
        'max_dd_points': round(max_dd_points, 2),
        'ret_pct': ret_pct,
        'max_dd_pct': round(dd_pct, 2),
        'sharpe': round(sharpe, 2),
        'sharpe_reliable': bool(n_days >= 20),
        'sortino': round(sortino, 2),
        'calmar': round(calmar, 2),
        'trades': nt,
        'win_rate_pct': wr,
        'profit_factor': pf,
        'expectancy_usd': exp_usd,
        'expectancy_points': exp_pts,
        'avg_hold_min': avg_h,
        'med_hold_min': med_h,
        'max_consec_losses': max_cl,
        'trading_days': int(n_days),
    }


def _current_alignment(
    indicators: dict[int, dict[str, np.ndarray]], spec: dict[str, Any]
) -> tuple[dict[int, int], float, int, int]:
    """Apply the same closed-bar and first-episode test as the event builder."""
    now = int(indicators[60]['end'][-1])
    times = np.array([now - 60, now], dtype=np.int64)
    direction, first = _entry_directions(indicators, spec, times)
    states = {s: int(_closed_values(indicators, s, 'state', times)[-1]) for s in PERIODS}
    return states, float(indicators[60]['dif'][-1]), int(direction[-1]), int(first[-1])


def _bias(side: int) -> str:
    return 'LONG' if side == 1 else ('SHORT' if side == -1 else 'NEUTRAL')


def _q_text(side: int) -> str:
    return 'BUY' if side == 1 else ('SELL' if side == -1 else '无')


def _consensus(states: dict[int, int], seconds: tuple[int, ...]) -> int:
    values = {states[s] for s in seconds}
    return values.pop() if len(values) == 1 else 0


def _build_condition_checks(
    spec: dict[str, Any],
    indicators: dict[int, dict[str, np.ndarray]],
    native: dict[int, dict[str, np.ndarray]],
    risk_state: dict[str, Any],
) -> list[dict[str, Any]]:
    states, dif, episode, first = _current_alignment(indicators, spec)
    small = _consensus(states, spec['q_seconds'])
    trend = _consensus(states, spec['filter_seconds'])
    atr5 = float(native[300]['atr'][-1])
    sl_pts = risk_state['planned_next_sl_points']
    tr_pts = risk_state['current_trail_pullback_points']

    def describe(seconds: tuple[int, ...]) -> str:
        return ' · '.join(f'{Q_LABELS[s]} {_q_text(states[s])}' for s in seconds)

    return [
        {
            'name': 'M1、M5、M15 Q 同向',
            'category': '入场',
            'passed': small != 0,
            'bias': _bias(small),
            'detail': describe(spec['q_seconds']),
        },
        {
            'name': 'M1 MACD(20,100,30) DIF 同向',
            'category': '入场',
            'passed': episode != 0,
            'bias': _bias(int(np.sign(dif))),
            'detail': f'DIF {dif:+.4f}，正值看多，负值看空，零值不触发',
        },
        {
            'name': '小周期 Q 与 DIF 首次共振',
            'category': '入场',
            'passed': first != 0,
            'bias': _bias(episode),
            'detail': '本分钟首次共振' if first else ('本段共振已持续，不重复入场' if episode else '等待新共振'),
        },
        {
            'name': 'M30、H1、H4 Q 同向确认',
            'category': '顺势',
            'passed': trend != 0 and (not episode or trend == episode),
            'bias': _bias(trend),
            'detail': describe(spec['filter_seconds']) + '。仅在首次共振时确认',
        },
        {
            'name': '3 倍 M5 Wilder ATR30',
            'category': '止损',
            'passed': math.isfinite(atr5),
            'bias': 'NEUTRAL',
            'detail': f'当前 ATR30 为 {atr5:.2f} 点，下笔初始止损 {sl_pts:.2f} 点，限制在 6 至 18 点',
        },
        {
            'name': '锁盈与 M5 ATR30 追踪',
            'category': '止盈',
            'passed': math.isfinite(atr5),
            'bias': 'NEUTRAL',
            'detail': f'最高浮盈满 12 点锁 +2 点，满 18 点后回撤 2 倍 M5 ATR30（当前 {tr_pts:.2f} 点）。保护线只收紧',
        },
        {
            'name': 'M30 反向 Q 信号',
            'category': '退出',
            'passed': states[spec['exit_seconds']] != 0,
            'bias': _bias(states[spec['exit_seconds']]),
            'detail': f'当前 M30 Q 为 {_q_text(states[spec["exit_seconds"]])}，新反向信号触发平仓',
        },
    ]


def _safe_round(val: float, digits: int = 2) -> float | None:
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return None
    return round(float(val), digits)


def _build_signal_proximity(
    indicators: dict[int, dict[str, np.ndarray]],
    live_mid: float,
    position: dict[str, Any] | None,
    risk_state: dict[str, Any],
) -> dict[str, Any]:
    """Only closed directions count. The live quote cannot complete a Q bar."""
    spec = STRATEGY_META[PRIMARY_STRATEGY_ID]['spec']
    states, dif, episode, first = _current_alignment(indicators, spec)
    dif_side = int(np.sign(dif))
    # Show blockers for this episode, otherwise use H4 as the comparison direction.
    target = episode or states[14400] or dif_side
    if position:
        target = 1 if position['side'] == 'LONG' else -1
    side_cn = '做多' if target == 1 else ('做空' if target == -1 else '等待方向')
    items = []

    def item(key: str, label: str, side: int, value: str) -> None:
        passed = side != 0 and side == target
        items.append({
            'key': key,
            'label': label,
            'passed': passed,
            'bias': _bias(side),
            'value': value,
            'hint': '已同向' if passed else ('无方向' if not side else '等待收盘同向'),
        })

    for sec in spec['q_seconds']:
        item(f'Q{sec // 60}', f'{Q_LABELS[sec]} Q', states[sec], _q_text(states[sec]))
    item('MACD', 'M1 MACD(20,100,30)', dif_side, f'DIF {dif:+.4f}')
    for sec in spec['filter_seconds']:
        item(f'Q{sec // 60}', f'{Q_LABELS[sec]} Q', states[sec], _q_text(states[sec]))

    missing = [it['label'] for it in items if not it['passed']]
    total = len(items)
    matched = total - len(missing)
    if position:
        mfe = float(position['mfe_points'])
        held = '持多' if target == 1 else '持空'
        locked = float(position['locked_points'])
        if position['trail_active']:
            stage = 'HOLDING_TRAIL'
            headline = f"{held} · M5 ATR30 追踪中，保护线 {locked:+.2f} 点，当前回撤距离 {risk_state['current_trail_pullback_points']:.2f} 点"
        elif locked > 0:
            stage = 'HOLDING_LOCKED'
            headline = f'{held} · 保护线 {locked:+.2f} 点，距 18 点启动追踪还差 {max(0.0, 18 - mfe):.2f} 点'
        else:
            stage = 'HOLDING_INIT'
            headline = f'{held} · 最高浮盈 {mfe:+.2f} 点，距 12 点锁盈 +2 还差 {max(0.0, 12 - mfe):.2f} 点'
        headline += '。M30 Q 出现新反向信号时退出'
    elif episode and not first:
        stage = 'ALIGNED' if not missing else 'COUNTER_TREND'
        headline = f'{matched}/{total} · {side_cn}共振已持续，本段不追入，等待下一次首次共振'
    elif first and missing:
        stage = 'COUNTER_TREND'
        headline = f'{matched}/{total} · {side_cn}首次共振时 {"、".join(missing)} 未同向，本段不追入'
    elif first:
        stage = 'ALIGNED'
        headline = f'{total}/{total} · {side_cn}首次共振，M30、H1、H4 同向确认'
    else:
        stage = 'NEAR_ENTRY' if len(missing) == 1 else 'BUILDING'
        headline = f'{matched}/{total} · {side_cn}，等待 M1、M5、M15 Q 与 DIF 首次共振及大周期同向'

    return {
        'stage': stage,
        'target_side': _bias(target),
        'matched': matched,
        'total': total,
        'episode_active': episode != 0,
        'episode_fresh': first != 0,
        'headline': headline,
        'items': items,
    }


class StrategyView:
    """Shared rendering and simulation for one injected Bid feed."""

    sid = PRIMARY_STRATEGY_ID
    strategy_meta = STRATEGY_META[PRIMARY_STRATEGY_ID]
    chart_period = None
    _proximity = staticmethod(_build_signal_proximity)

    @staticmethod
    def _describe_market(quote, indicators, native):
        quote.update({
            'm5_atr': round(float(native[300]['atr'][-1]), 2),
            'm15_atr': round(float(native[900]['atr'][-1]), 2),
        })

        signal_matrix = []
        for s in PERIODS:
            if s not in indicators:
                continue
            ind = indicators[s]
            st = int(ind['state'][-1])
            sig_idx = np.flatnonzero(ind['signal'] != 0)
            last_sig_label = '无'
            last_sig_bj = ''
            if len(sig_idx):
                li = int(sig_idx[-1])
                last_sig_label = 'BUY' if int(ind['signal'][li]) == 1 else 'SELL'
                last_sig_bj = _fmt_ts(int(ind['end'][li]), BJ)
            signal_matrix.append({
                'tf': TF_LABELS[s],
                'seconds': s,
                'q_state': 'BUY' if st == 1 else ('SELL' if st == -1 else 'NONE'),
                'macd_dif': round(float(ind['dif'][-1]), 3),
                'close': round(float(ind['close'][-1]), 2),
                'bar_end_bj': _fmt_ts(int(ind['end'][-1]), BJ),
                'last_signal': last_sig_label,
                'last_signal_bj': last_sig_bj,
            })

        def _reg_label(val: int) -> str:
            return 'BULL' if val == 1 else ('BEAR' if val == -1 else 'NEUTRAL')

        regime_states = [
            {
                'name': f'{Q_LABELS[sec]} Q 同向' + (' / 反向退出' if sec == 1800 else ''),
                'state': _reg_label(int(indicators[sec]['state'][-1])),
            }
            for sec in FILTER_PERIODS if sec in indicators
        ]

        return signal_matrix, regime_states

    @staticmethod
    def _bar_fields(ind, j):
        st = int(ind['state'][j])
        dif_v = float(ind['dif'][j])
        dea_v = float(ind['dea'][j])
        return {
            'q_state': 'BUY' if st == 1 else ('SELL' if st == -1 else 'NONE'),
            'qt_mid': _safe_round(ind['m'][j], 2),
            'qt_upper': _safe_round(ind['upper'][j], 2),
            'qt_lower': _safe_round(ind['lower'][j], 2),
            'macd_dif': _safe_round(dif_v, 3),
            'macd_dea': _safe_round(dea_v, 3),
            'macd_hist': _safe_round(2.0 * (dif_v - dea_v), 3),
            'atr': _safe_round(ind['atr'][j], 2),
        }

    def _describe_execution(self, bundle, run, pos):
        cond_checks = _build_condition_checks(
            self.strategy_meta['spec'], bundle['indicators'], bundle['native'], run['risk_state']
        )
        if pos is not None:
            status = 'HOLDING_LONG' if pos['side'] == 'LONG' else 'HOLDING_SHORT'
            status_label = f"模拟持{'多' if pos['side'] == 'LONG' else '空'} {pos['lots']} 手（{'2 倍 M5 ATR30 追踪中' if pos['trail_active'] else ('保护线锁盈 +2 点' if pos['locked_points'] > 0 else '初始 3 倍 M5 ATR30 止损保护中')}）"
        else:
            trend_ok = all(c['passed'] for c in cond_checks if c['category'] == '顺势')
            status = 'FLAT_READY' if trend_ok else 'FLAT_FILTERED'
            status_label = '空仓待机（M30、H1、H4 同向，仅在小周期首次共振时检查入场）' if trend_ok else '空仓观望（M30、H1、H4 未同时确认入场方向）'

        return cond_checks, status, status_label

    @staticmethod
    def _extra_fields(bundle):
        return {}

    def __init__(self, tick_feed) -> None:
        self._lock = threading.Lock()
        self._tape_cache_ind = None
        self._bundle_cache = {}
        self._tick_feed = tick_feed

    def _paper_start(self, now_ts: int) -> int:
        return now_ts // 60 * 60

    def _compute_bundle(self, period: str = 'dec_live', window_days: int | None = None) -> dict[str, Any]:
        if period not in PERIOD_PRESETS:
            raise ValueError('未知行情区间')
        t0 = time.perf_counter()
        times, ohlc, src_label, indicators, native = self._get_indicators(period)
        latest_ts = int(times[-1])
        w_end = latest_ts + 60
        p_key = period
        preset = PERIOD_PRESETS[p_key]
        p_label = preset['label']
        if p_key == 'dec_live':
            w_start = self._paper_start(int(time.time()))
        elif p_key == 'ec02_native':
            w_start = self._validation_start
        else:
            anchor = int(datetime(*preset['anchor_utc2'], tzinfo=TZ2).timestamp())
            w_start = max(int(times[0]) + 300, anchor)
        cache_key = (latest_ts, p_key)
        with self._lock:
            cached = self._bundle_cache.get(cache_key)
            if cached is not None and cached['w_start'] == w_start:
                return cached

        replay = p_key in REPLAY_PERIODS
        run = self._replay_bars if replay else self._run_window
        w_times, runs = run(times, ohlc, indicators, native, w_start, w_end)

        q24_mask = times >= (latest_ts - 86400)
        q24_ohlc = ohlc[q24_mask]
        mid = float(ohlc[-1, 3])
        open_24h = float(q24_ohlc[0, 0])
        chg_24h = mid - open_24h
        quote = {
            'mid': None,
            'bid': round(mid, 2),
            'ask': None,
            'spread': None,
            'is_live_tick': False,
            'tick_source': src_label,
            'open_24h': round(open_24h, 2),
            'high_24h': round(float(q24_ohlc[:, 1].max()), 2),
            'low_24h': round(float(q24_ohlc[:, 2].min()), 2),
            'change_24h_usd': round(chg_24h, 2),
            'change_24h_points': round(chg_24h, 2),
            'change_24h_pct': round(100.0 * chg_24h / open_24h, 2) if open_24h > 0 else 0.0,
        }
        signal_matrix, regime_states = self._describe_market(quote, indicators, native)

        bundle = {
            'latest_ts': latest_ts,
            'times': times,
            'ohlc': ohlc,
            'period_key': p_key,
            'replay': replay,
            'period_label': p_label,
            'w_start': w_start,
            'w_end': w_end,
            'w_times': w_times,
            'src_label': src_label,
            'compute_ms': round((time.perf_counter() - t0) * 1000, 1),
            'indicators': indicators,
            'native': native,
            'runs': runs,
            'quote': quote,
            'signal_matrix': signal_matrix,
            'regime_states': regime_states,
        }
        with self._lock:
            self._bundle_cache[cache_key] = bundle
        return bundle

    def list_strategies(self, sizing: str = 'lot001', period: str = 'dec_live', window_days: int | None = None) -> dict[str, Any]:
        sz_key = _normalize_sizing(sizing)
        bundle = self._compute_bundle(period, window_days)
        meta = self.strategy_meta
        run = bundle['runs'][(self.sid, sz_key)]
        pos = run['position']
        return {
            'meta': self._build_meta(bundle),
            'quote': bundle['quote'],
            'strategies': [{
                'id': self.sid,
                'name': meta['name'],
                'short_name': meta['short_name'],
                'badge': meta['badge'],
                'mode': meta['mode'],
                'mode_label': meta['mode_label'],
                'summary': meta['summary'],
                'active_positions': 1 if pos else 0,
                'current_side': pos['side'] if pos else 'FLAT',
                'window_metrics': run['metrics'],
                'benchmark_18m': None,
            }],
        }

    def get_snapshot(
        self,
        strategy_id: str | None = None,
        sizing: str = 'lot001',
        timeframe: str = '15m',
        bars: int = 1200,
        period: str = 'dec_live',
        window_days: int | None = None,
        focus_ts: int | None = None,
    ) -> dict[str, Any]:
        sid_norm = self.sid if strategy_id is None else strategy_id
        if sid_norm != self.sid:
            raise KeyError(f"未知策略: {sid_norm}")
        sz_key = _normalize_sizing(sizing)
        if timeframe not in TF_MAP:
            raise ValueError(f'timeframe 仅支持 {", ".join(TF_MAP.keys())}')

        bundle = self._compute_bundle(period, window_days)
        meta_cfg = self.strategy_meta
        run = bundle['runs'][(sid_norm, sz_key)]
        timeframe = self.chart_period or timeframe
        tf_sec = TF_MAP[timeframe]

        if tf_sec not in bundle['indicators']:
            raise ValueError('该周期还没有可用的已收盘行情，请切换到 1m')
        ind = bundle['indicators'][tf_sec]
        n_ind = len(ind['start'])
        if focus_ts is not None and n_ind > bars:
            center_idx = int(np.searchsorted(ind['start'], focus_ts, side='right') - 1)
            start_idx = max(0, min(n_ind - bars, center_idx - bars // 3))
            end_idx = min(n_ind, start_idx + bars)
        else:
            start_idx = max(0, n_ind - bars)
            end_idx = n_ind

        candles = []
        for j in range(start_idx, end_idx):
            candles.append({
                'time': int(ind['start'][j]),
                'open': round(float(ind['open'][j]), 2),
                'high': round(float(ind['high'][j]), 2),
                'low': round(float(ind['low'][j]), 2),
                'close': round(float(ind['close'][j]), 2),
                'is_forming': False,
                'source': 'EXNESS_BID' if ind['supplement'][j] else 'EC02',
                **self._bar_fields(ind, j),
            })

        live_tick = None if bundle['replay'] else self._tick_feed.get_latest_tick()
        live_ticks_tail = (
            self._tick_feed.get_ticks_after(int(bundle['latest_ts']) + 60)
            if live_tick and live_tick.get('is_fresh') else []
        )

        if (tf_sec not in (180, 86400) and not bundle['replay'] and end_idx == n_ind
                and n_ind > 0 and live_tick and live_tick.get('is_fresh')
                and (tf_sec == 60 or bundle['validation_ready'])):
            last_end = int(ind['end'][-1])
            last_q = candles[-1]['q_state'] if candles else 'NONE'
            forming = _build_forming_bar(
                bundle['times'], bundle['ohlc'], tf_sec, last_end, last_q, live_ticks=live_ticks_tail
            )
            if forming is not None:
                forming.update(self._bar_fields(ind, -1))
                candles.append(forming)

        chart_min_ts = candles[0]['time'] if candles else 0
        chart_max_ts = candles[-1]['time'] if candles else 0
        offset = 7200 if tf_sec == 14400 else 0

        def _align_bar_time(ts: int) -> int:
            j = int(np.searchsorted(ind['start'], ts, side='right') - 1)
            if j >= 0 and ts < ind['end'][j]:
                return int(ind['start'][j])
            if candles and candles[-1]['is_forming'] and ts >= candles[-1]['time']:
                return int(candles[-1]['time'])
            return ((ts + offset) // tf_sec) * tf_sec - offset

        markers = []
        for tr in run['trades']:
            et = _align_bar_time(tr['entry_ts'])
            xt = _align_bar_time(tr['exit_ts'])
            if chart_min_ts <= et <= chart_max_ts:
                markers.append({
                    'time': et,
                    'trade_uid': tr['trade_uid'],
                    **({'origin': tr['origin']} if 'origin' in tr else {}),
                    'trade_id': tr['id'],
                    'side': tr['side'],
                    'kind': 'ENTRY',
                    'price': tr['entry_price'],
                    'label': f"{'开多' if tr['side']=='LONG' else '开空'} @{tr['entry_price']:.1f}",
                    'points': tr['points'],
                    'pnl_usd': tr['pnl_usd'],
                    'reason': '',
                    'sub_strategy': tr['sub_strategy'],
                })
            if chart_min_ts <= xt <= chart_max_ts:
                markers.append({
                    'time': xt,
                    'trade_uid': tr['trade_uid'],
                    **({'origin': tr['origin']} if 'origin' in tr else {}),
                    'trade_id': tr['id'],
                    'side': tr['side'],
                    'kind': 'EXIT',
                    'price': tr['exit_price'],
                    'label': f"平{'多' if tr['side']=='LONG' else '空'} {tr['points']:+.1f}点",
                    'points': tr['points'],
                    'pnl_usd': tr['pnl_usd'],
                    'reason': tr['reason'],
                    'sub_strategy': tr['sub_strategy'],
                })
        pos = run['position']
        if pos is not None:
            et = _align_bar_time(pos['entry_ts'])
            if chart_min_ts <= et <= chart_max_ts:
                markers.append({
                    'time': et,
                    'trade_uid': 'OPEN_POS',
                    **({'origin': pos['origin']} if 'origin' in pos else {}),
                    'trade_id': 0,
                    'side': pos['side'],
                    'kind': 'ENTRY',
                    'price': pos['entry_price'],
                    'label': f"持{'多' if pos['side']=='LONG' else '空'} @{pos['entry_price']:.1f}",
                    'points': pos['floating_points'],
                    'pnl_usd': pos['floating_pnl_usd'],
                    'reason': '持仓中',
                    'sub_strategy': meta_cfg['short_name'],
                })
        cutoff = run.get('cutoff_position')
        if cutoff:
            et = _align_bar_time(cutoff['entry_ts'])
            if chart_min_ts <= et <= chart_max_ts:
                markers.append({
                    'time': et, 'trade_uid': 'NATIVE_CUTOFF', 'trade_id': 0,
                    'origin': cutoff['origin'], 'kind': 'ENTRY', 'side': cutoff['side'],
                    'price': cutoff['entry_price'], 'points': None, 'pnl_usd': None,
                    'label': '原生验证 · 截止时未平仓', 'reason': '未计收益',
                    'sub_strategy': meta_cfg['short_name'],
                })
        markers.sort(key=lambda m: (m['time'], 0 if m['kind'] == 'ENTRY' else 1))

        w_times = bundle['w_times']
        curve = run['curve']
        bal_curve = run['balance_curve']
        pts_curve = run['points_curve']
        step = max(1, len(w_times) // 400)
        eq_pts = [
            {
                'time': int(w_times[i]),
                'equity': round(float(curve[i]) / 100.0, 2),
                'balance': round(float(bal_curve[i]) / 100.0, 2),
                'points': round(float(pts_curve[i]) / 100.0, 2),
            }
            for i in range(0, len(w_times), step)
        ]
        if len(w_times) and (not eq_pts or eq_pts[-1]['time'] != int(w_times[-1])):
            eq_pts.append({
                'time': int(w_times[-1]),
                'equity': round(float(curve[-1]) / 100.0, 2),
                'balance': round(float(bal_curve[-1]) / 100.0, 2),
                'points': round(float(pts_curve[-1]) / 100.0, 2),
            })

        cond_checks, status, status_label = self._describe_execution(bundle, run, pos)

        strategy_cards = [{
            'id': sid_norm,
            'name': meta_cfg['name'],
            'short_name': meta_cfg['short_name'],
            'badge': meta_cfg['badge'],
            'mode': meta_cfg['mode'],
            'mode_label': meta_cfg['mode_label'],
            'current_side': pos['side'] if pos else 'FLAT',
            'window_points': run['metrics']['net_points'],
            'window_pnl': run['metrics']['net_pnl'],
            'window_dd': run['metrics']['max_dd_pct'],
            'window_trades': run['metrics']['trades'],
            'sharpe_18m': None,
            'points_18m': None,
        }]

        quote_out, pos_out, metrics_out = self._apply_live_tick_overlay(
            bundle['quote'], pos, run['metrics'], sz_key, live_tick
        )
        strategy_cards[0]['window_points'] = metrics_out['net_points']
        strategy_cards[0]['window_pnl'] = metrics_out['net_pnl']
        proximity = self._proximity(bundle['indicators'], float(quote_out['bid']), pos_out, run['risk_state'])

        return {
            'meta': self._build_meta(bundle, live_tick),
            'daily': self._daily(bundle, run, pos_out, sz_key, live_tick),
            'quote': quote_out,
            'strategy': {
                'id': sid_norm,
                'name': meta_cfg['name'],
                'short_name': meta_cfg['short_name'],
                'badge': meta_cfg['badge'],
                'params_tag': meta_cfg['params_tag'],
                'mode': meta_cfg['mode'],
                'mode_label': meta_cfg['mode_label'],
                'sizing': sz_key,
                'sizing_label': SIZING_SPECS[sz_key]['label'],
                'usd_per_point': SIZING_SPECS[sz_key]['usd_per_point'],
                'summary': meta_cfg['summary'],
                'rules': meta_cfg['rules'],
                'benchmark_18m': None,
            },
            'strategy_cards': strategy_cards,
            'signal_matrix': bundle['signal_matrix'],
            'regime_states': bundle['regime_states'],
            'condition_checks': cond_checks,
            'signal_proximity': proximity,
            **self._extra_fields(bundle),
            'live_execution': {
                'status': status,
                'status_label': status_label,
                'position': pos_out,
                'sub_positions': [],
                'risk_state': run['risk_state'],
            },
            'metrics': metrics_out,
            'timeframe': timeframe,
            'candles': candles,
            'markers': markers,
            'equity_curve': eq_pts,
            'trades': list(reversed(run['trades'])),
            **({'cutoff_position': cutoff} if 'timeline' in bundle else {}),
        }

    @staticmethod
    def _apply_live_tick_overlay(
        base_quote: dict[str, Any],
        base_pos: dict[str, Any] | None,
        base_metrics: dict[str, Any],
        sz_key: str,
        live_tick: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
        quote_out = dict(base_quote)
        pos_out = dict(base_pos) if base_pos is not None else None
        metrics_out = dict(base_metrics)
        if not live_tick or not live_tick.get('is_fresh'):
            quote_out['is_live_tick'] = False
            quote_out.setdefault('tick_source', 'EC02')
            return quote_out, pos_out, metrics_out

        mid = float(live_tick['mid'])
        bid = float(live_tick['bid'])
        ask = float(live_tick['ask'])
        spread = float(live_tick['spread'])
        open_24h = float(quote_out['open_24h'])
        chart_price = bid
        chg_24h = chart_price - open_24h
        quote_out.update({
            'mid': round(mid, 2),
            'bid': round(bid, 2),
            'ask': round(ask, 2),
            'spread': round(spread, 2),
            'high_24h': round(max(float(quote_out['high_24h']), chart_price), 2),
            'low_24h': round(min(float(quote_out['low_24h']), chart_price), 2),
            'change_24h_usd': round(chg_24h, 2),
            'change_24h_points': round(chg_24h, 2),
            'change_24h_pct': round(100.0 * chg_24h / open_24h, 2) if open_24h > 0 else 0.0,
            'is_live_tick': True,
            'tick_source': live_tick['source'],
        })

        if pos_out is not None:
            side_num = 1 if pos_out['side'] == 'LONG' else -1
            cur_exit = bid if side_num == 1 else ask
            old_fl_pts = float(pos_out['floating_points'])
            new_fl_pts = round(side_num * (cur_exit - float(pos_out['entry_price'])), 2)
            usd_per_pt = float(SIZING_SPECS[sz_key]['usd_per_point'])
            new_fl_usd = round(new_fl_pts * usd_per_pt, 2)
            delta_pts = new_fl_pts - old_fl_pts
            delta_usd = delta_pts * usd_per_pt
            pos_out['current_exit_quote'] = round(cur_exit, 2)
            pos_out['floating_points'] = new_fl_pts
            pos_out['floating_pnl_usd'] = new_fl_usd
            if new_fl_pts > float(pos_out['mfe_points']):
                pos_out['mfe_points'] = new_fl_pts
                pos_out['mfe_usd'] = new_fl_usd
            pos_out['holding_minutes'] = round(max(float(pos_out['holding_minutes']), (live_tick['ts'] - int(pos_out['entry_ts'])) / 60.0), 1)

            metrics_out['net_points'] = round(float(metrics_out['net_points']) + delta_pts, 2)
            metrics_out['net_pnl'] = round(float(metrics_out['net_pnl']) + delta_usd, 2)
            metrics_out['equity'] = round(float(metrics_out['equity']) + delta_usd, 2)
            metrics_out['ret_pct'] = round(float(metrics_out['net_pnl']) / 10.0, 2)

        return quote_out, pos_out, metrics_out

    def get_live_tick(
        self,
        sizing: str = 'lot001',
        timeframe: str = '15m',
        period: str = 'dec_live',
        window_days: int | None = None,
    ) -> dict[str, Any]:
        """Latest quote, forming candle and live floating PnL."""
        sz_key = _normalize_sizing(sizing)
        if timeframe not in TF_MAP:
            raise ValueError(f'timeframe 仅支持 {", ".join(TF_MAP.keys())}')

        bundle = self._compute_bundle(period, window_days)
        live_tick = None if bundle['replay'] else self._tick_feed.get_latest_tick()
        live_ticks_tail = (
            self._tick_feed.get_ticks_after(int(bundle['latest_ts']) + 60)
            if live_tick and live_tick.get('is_fresh') else []
        )
        run = bundle['runs'][(self.sid, sz_key)]
        quote_out, pos_out, metrics_out = self._apply_live_tick_overlay(
            bundle['quote'], run['position'], run['metrics'], sz_key, live_tick
        )

        timeframe = self.chart_period or timeframe
        tf_sec = TF_MAP[timeframe]
        ind = bundle['indicators'].get(tf_sec)
        forming = None
        if (tf_sec not in (180, 86400) and ind is not None and len(ind['end']) > 0
                and live_tick and live_tick.get('is_fresh')
                and (tf_sec == 60 or bundle['validation_ready'])):
            fields = self._bar_fields(ind, -1)
            last_q = fields['q_state']
            forming = _build_forming_bar(
                bundle['times'], bundle['ohlc'], tf_sec, int(ind['end'][-1]), last_q, live_ticks=live_ticks_tail
            )
            if forming is not None:
                forming.update(fields)

        meta = self._build_meta(bundle, live_tick)
        proximity = self._proximity(bundle['indicators'], float(quote_out['bid']), pos_out, run['risk_state'])
        return {
            'meta': {
                **({'ec02':meta['ec02']} if 'ec02' in meta else {}),
                **({'timeline': meta['timeline']} if 'timeline' in meta else {}),
                'strategy_id': self.sid,
                'paper_start_ts': meta['paper_start_ts'],
                'paper_decisions': meta['paper_decisions'],
                'live_trading_enabled': meta['live_trading_enabled'],
                'updated_at_epoch': meta['updated_at_epoch'],
                'updated_at_bj': meta['updated_at_bj'],
                'latest_bar_age_seconds': meta['latest_bar_age_seconds'],
                'is_live_fresh': meta['is_live_fresh'],
                'is_tick_live': meta['is_tick_live'],
                'data_source': meta['data_source'],
                'spread_points': meta['spread_points'],
                'latest_1m_epoch': int(bundle['latest_ts']),
            },
            'quote': quote_out,
            'daily': self._daily(bundle, run, pos_out, sz_key, live_tick)[:1],
            'position': pos_out,
            'metrics': {
                'net_points': metrics_out['net_points'],
                'net_pnl': metrics_out['net_pnl'],
                'equity': metrics_out['equity'],
                'ret_pct': metrics_out['ret_pct'],
            },
            'forming_candle': forming,
            'signal_proximity': proximity,
            **self._extra_fields(bundle),
        }

    def _build_meta(self, bundle: dict[str, Any], live_tick: dict[str, Any] | None = None) -> dict[str, Any]:
        latest_end = bundle['latest_ts'] + 60
        is_tick_live = bool(live_tick and live_tick.get('is_fresh'))
        if is_tick_live and live_tick is not None:
            upd_epoch = int(live_tick['ts'])
            upd_bj = str(live_tick['updated_at_bj'])
            upd_utc2 = str(live_tick['updated_at_utc2'])
            age_sec = int(round(float(live_tick['age_seconds'])))
            spread_pts = float(live_tick['spread'])
            src_label = f"{live_tick['source']} + 1m 历史预热"
        else:
            upd_epoch = latest_end
            upd_bj = _fmt_ts(latest_end, BJ)
            upd_utc2 = _fmt_ts(latest_end, TZ2)
            age_sec = max(0, int(time.time()) - latest_end)
            spread_pts = None
            src_label = bundle['src_label']
        window_days = max(1, round((bundle['w_end'] - bundle['w_start']) / 86400))
        return {
            'symbol': 'XAUUSD',
            'updated_at_epoch': upd_epoch,
            'updated_at_utc2': upd_utc2,
            'updated_at_bj': upd_bj,
            'latest_bar_age_seconds': age_sec,
            'is_live_fresh': is_tick_live or (age_sec <= 300),
            'is_tick_live': is_tick_live,
            'data_source': src_label,
            'spread_points': spread_pts,
            'spread_usd': spread_pts,
            'period': bundle['period_key'],
            'period_label': bundle['period_label'],
            'window_days': window_days,
            'window_start_utc2': _fmt_ts(bundle['w_start'], TZ2),
            'window_start_bj': _fmt_ts(bundle['w_start'], BJ),
            'compute_ms': bundle['compute_ms'],
            'execution_mode': 'BAR_REPLAY' if bundle['replay'] else 'PAPER_SIMULATION',
        }
