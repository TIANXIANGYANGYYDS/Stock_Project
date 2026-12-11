"""Read-only live XAUUSD single-strategy multi-timeframe signal & pure-gold-points paper service.

Finalized Single Core Strategy (A_BI_Q60_ATR):
  - Indicators : Q-Trend (period=200, ATR=14, mult=0.8), 1m MACD (8, 21, 5), Wilder ATR14 (5m & 15m)
  - Entry (BI) : Q1 + Q5 + Q15 aligned + 1m MACD(8,21,5) DIF aligned + 1H Q-Trend (Q60) aligned (first bar of episode)
  - Initial SL : 3.0 x 5mATR14 gold points, clamped to [6.00, 22.00] points
  - Mid-stage  : MFE >= 15.00 points -> raise stop to +3.00 points (lock profit)
  - Dynamic TP : MFE >= 20.00 points -> trail by 1.5 x 15mATR14 gold points from MFE (uncapped)
  - Signal Exit: Q30 (30m Q-Trend) fresh opposite signal
  - Sizing     : Fixed 0.01 / 0.05 (default) / 0.10 lots (purely scales USD PnL; 0% effect on gold points)
"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
from dotenv import dotenv_values
from pymongo import MongoClient

from app.quant.research.factors import FactorBar, _adx, _atr, _true_ranges

logger = logging.getLogger(__name__)

from app.services.xauusd_tick_feed import XauusdTickFeed

UTC = timezone.utc
TZ2 = timezone(timedelta(hours=2))
BJ = timezone(timedelta(hours=8))

PERIODS = (60, 300, 900, 1800, 3600, 14400)
TF_MAP = {'1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '4h': 14400}
TF_LABELS = {60: '1m', 300: '5m', 900: '15m', 1800: '30m', 3600: '1h', 14400: '4h'}

PERIOD_PRESETS: dict[str, dict[str, Any]] = {
    'dec_live': {'label': '12月实盘 (12.01起)', 'anchor_utc2': (2026, 12, 1)},
    'nov_valid': {'label': '11月验证至今 (11.01起)', 'anchor_utc2': (2026, 11, 1)},
    'oct_oos': {'label': '10月样本外至今 (10.01起)', 'anchor_utc2': (2026, 10, 1)},
    'h2_2026': {'label': '下半年全段 (07.01起)', 'anchor_utc2': (2026, 7, 1)},
}

SIZING_SPECS: dict[str, dict[str, Any]] = {
    'lot001': {'qty_oz': 1, 'lots': 0.01, 'usd_per_point': 1.0, 'label': '固定 0.01 手 (1盎司 · 1点=$1)'},
    'lot005': {'qty_oz': 5, 'lots': 0.05, 'usd_per_point': 5.0, 'label': '固定 0.05 手 (5盎司 · 1点=$5)'},
    'lot010': {'qty_oz': 10, 'lots': 0.10, 'usd_per_point': 10.0, 'label': '固定 0.10 手 (10盎司 · 1点=$10)'},
}
LEGACY_SIZING_ALIASES: dict[str, str] = {
    'fixed05': 'lot005',
    'eq25': 'lot005',
}

PRIMARY_STRATEGY_ID = 'A_BI_Q60_ATR'
LEGACY_STRATEGY_ALIASES: dict[str, str] = {
    'H_BI_ATR': PRIMARY_STRATEGY_ID,
    'H_BI_UNI': PRIMARY_STRATEGY_ID,
    'PORT_HA_DUAL': PRIMARY_STRATEGY_ID,
    'H_BI_OPT': PRIMARY_STRATEGY_ID,
    'A_S_OPT': PRIMARY_STRATEGY_ID,
    'B_BI_OPT': PRIMARY_STRATEGY_ID,
    'PORT_ALL_4WAY': PRIMARY_STRATEGY_ID,
}

HALF_SPREAD_CENTS = 25  # 0.50 gold points total spread (Bid = Mid - 0.25, Ask = Mid + 0.25)
INITIAL_BALANCE_CENTS = 100000  # $1,000.00

HISTORY_TAPE_PATH = Path('/home/txy/Documents/Codex/2026-12-03/stock-xauusd/work/xau-long-study/tape-1m-202506-20261208.npz')
READER_ENV_PATH = Path.home() / '.config/xauusd/reader.env'

# Finalized single live strategy empirically validated across 52,910 SL/TP + 175 indicator-grid backtests
STRATEGY_META: dict[str, dict[str, Any]] = {
    PRIMARY_STRATEGY_ID: {
        'id': PRIMARY_STRATEGY_ID,
        'name': 'A双向 · 1H顺势（纯黄金点数动态ATR终极版）',
        'short_name': 'A双向 · 1H顺势',
        'badge': '唯一主力定版',
        'mode': 'BI',
        'mode_label': '多空双向',
        'params_tag': 'Q-Trend mult=0.8 · ATR=14 · MACD(8,21,5)',
        'summary': '175组底层指标与5.29万组纯点数止损止盈双盲选第1名：2025.07–2026.12全周期净赚 +3,463.5 点（0.05手+$17,318），点数夏普 2.95，双倍点差仍赚 +2,478.3 点，零杂项开关。',
        'rules': [
            '底层指标参数：Q-Trend(period=200, ATR=14, mult=0.8)；MACD(8, 21, 5)；Wilder ATR14（5m 与 15m 纯黄金点数）',
            '开仓条件（零冷却/熔断杂项开关）：已收盘 Q1 + Q5 + Q15 三周期同向共振 + 1m MACD(8,21,5) DIF 同向 + 1H Q-Trend(Q60) 同向顺势（首次共振触发）',
            '初始动态止损：开仓即设 3.0 × 5mATR14 黄金点数，限制在 [6.00, 22.00] 点区间（与账户资金和手数无关）',
            '中段保本锁盈：持仓最高浮盈达到 15.00 点时，将保护止损抬升至 +3.00 点（防止高浮盈单反手变满额止损）',
            '动态回撤止盈：最高浮盈达到 20.00 点后激活追踪，从最高浮盈回撤 1.5 × 15mATR14 点数时锁盈平仓（不封顶）；Q30 出现新反向信号时强制平仓',
        ],
        'base_18m': {
            'net_points': 3463.5,
            'max_dd_pct_005': 46.3,
            'sharpe': 2.95,
            'sortino': 5.75,
            'win_rate': 47.7,
            'avg_hold_min': 205.9,
            'win_months': '14/18',
        },
        'spec': {
            'mode': 0,
            'q_seconds': (60, 300, 900),
            'macd_seconds': 60,
            'exit_seconds': 1800,
            'regime': 'Q60',
            'sl_atr_mult': 3.0,
            'sl_min_c': 600,
            'sl_max_c': 2200,
            'mid_act_c': 1500,
            'mid_lock_c': 300,
            'act_points_c': 2000,
            'trail_atr_mult': 1.5,
            'trail_atr_tf': 1,  # 1 = 15mATR
        },
    },
}

REASON_LABELS = {
    0: '初始ATR点数止损(跳空首价)',
    2: '退出周期Q30反向信号',
    4: '初始ATR点数止损(触价)',
    6: 'ATR动态点数回撤止盈(首价)',
    7: 'ATR动态点数回撤止盈(触价)',
    8: '中段保本锁盈+3点(首价)',
    9: '中段保本锁盈+3点(触价)',
}


def _normalize_sizing(sizing: str) -> str:
    s = LEGACY_SIZING_ALIASES.get(sizing, sizing)
    if s not in SIZING_SPECS:
        raise ValueError(f'sizing 仅支持 {", ".join(SIZING_SPECS.keys())}')
    return s


def _normalize_strategy(strategy_id: str) -> str:
    s = LEGACY_STRATEGY_ALIASES.get(strategy_id, strategy_id)
    if s not in STRATEGY_META:
        raise KeyError(f'未知策略: {strategy_id}')
    return s


def _benchmark_for_sizing(base_18m: dict[str, Any], sz_key: str) -> dict[str, Any]:
    usd_per_pt = SIZING_SPECS[sz_key]['usd_per_point']
    net_pts = float(base_18m['net_points'])
    dd_005 = float(base_18m['max_dd_pct_005'])
    est_dd = round(min(95.0, dd_005 * (0.28 if sz_key == 'lot001' else (1.0 if sz_key == 'lot005' else 1.65))), 1)
    return {
        'net_points': round(net_pts, 1),
        'net_pnl': round(net_pts * usd_per_pt, 2),
        'max_dd_pct': est_dd,
        'sharpe': float(base_18m['sharpe']),
        'sortino': float(base_18m['sortino']),
        'win_rate': float(base_18m['win_rate']),
        'avg_hold_min': float(base_18m['avg_hold_min']),
        'win_months': str(base_18m['win_months']),
    }


def _fmt_ts(ts: int, tz: timezone) -> str:
    return datetime.fromtimestamp(int(ts), tz).strftime('%Y-%m-%d %H:%M')


def _aggregate_bars(times: np.ndarray, ohlc: np.ndarray, seconds: int, offset_seconds: int = 0) -> dict[str, np.ndarray]:
    """Completed bars ONLY (en <= max_end) for strictly causal indicator computation."""
    if seconds == 60 and offset_seconds % 60 == 0:
        return {
            'start': times.copy(),
            'end': times + 60,
            'open': ohlc[:, 0].copy(),
            'high': ohlc[:, 1].copy(),
            'low': ohlc[:, 2].copy(),
            'close': ohlc[:, 3].copy(),
            'minute_count': np.ones(len(times), dtype=np.int64),
        }
    buckets = ((times + offset_seconds) // seconds) * seconds - offset_seconds
    cuts = np.flatnonzero(np.r_[True, buckets[1:] != buckets[:-1], True])
    n = len(cuts) - 1
    starts = np.empty(n, dtype=np.int64)
    ends = np.empty(n, dtype=np.int64)
    opens = np.empty(n, dtype=np.float64)
    highs = np.empty(n, dtype=np.float64)
    lows = np.empty(n, dtype=np.float64)
    closes = np.empty(n, dtype=np.float64)
    counts = np.empty(n, dtype=np.int64)
    max_end = int(times[-1]) + 60
    valid_n = 0
    for j in range(n):
        a, b = int(cuts[j]), int(cuts[j + 1])
        st = int(buckets[a])
        en = st + seconds
        if en > max_end:
            continue
        starts[valid_n] = st
        ends[valid_n] = en
        opens[valid_n] = ohlc[a, 0]
        highs[valid_n] = float(ohlc[a:b, 1].max())
        lows[valid_n] = float(ohlc[a:b, 2].min())
        closes[valid_n] = ohlc[b - 1, 3]
        counts[valid_n] = b - a
        valid_n += 1
    return {
        'start': starts[:valid_n],
        'end': ends[:valid_n],
        'open': opens[:valid_n],
        'high': highs[:valid_n],
        'low': lows[:valid_n],
        'close': closes[:valid_n],
        'minute_count': counts[:valid_n],
    }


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
    offset = 7200 if seconds == 14400 else 0
    latest_ts = int(times[-1])
    if live_ticks:
        latest_ts = max(latest_ts, int(live_ticks[-1][0] // 1000))
    cur_bucket_start = ((latest_ts + offset) // seconds) * seconds - offset
    if cur_bucket_start < last_completed_end:
        return None
    idx = np.searchsorted(times, cur_bucket_start, side='left')
    seg = ohlc[idx:] if idx < len(times) else np.zeros((0, 4), dtype=np.float64)
    tick_mids = [
        (bc + ac) / 200.0
        for ts_ms, bc, ac in (live_ticks or [])
        if (ts_ms // 1000) >= cur_bucket_start and (ts_ms // 1000) >= (int(times[-1]) + 60)
    ]
    if len(seg) == 0 and not tick_mids:
        return None
    if len(seg) > 0:
        o = float(seg[0, 0])
        h = float(seg[:, 1].max())
        l = float(seg[:, 2].min())
        c = float(seg[-1, 3])
        mcnt = int(len(seg))
        if tick_mids:
            h = max(h, max(tick_mids))
            l = min(l, min(tick_mids))
            c = tick_mids[-1]
    else:
        o = tick_mids[0]
        h = max(tick_mids)
        l = min(tick_mids)
        c = tick_mids[-1]
        mcnt = 0
    return {
        'time': int(cur_bucket_start),
        'open': round(o, 2),
        'high': round(h, 2),
        'low': round(l, 2),
        'close': round(c, 2),
        'q_state': last_q_state,
        'is_forming': True,
        'minute_count': mcnt,
        'tick_count': len(tick_mids),
    }


def _calc_qtrend_and_macd(
    bars: dict[str, np.ndarray],
    period: int = 200,
    atr_period: int = 14,
    mult: float = 0.8,
    macd_fast: int = 8,
    macd_slow: int = 21,
    macd_sig: int = 5,
) -> dict[str, np.ndarray]:
    o, h, l, c = bars['open'], bars['high'], bars['low'], bars['close']
    n = len(c)
    prev_c = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    tr[0] = h[0] - l[0]
    atr = np.full(n, np.nan, dtype=np.float64)
    if n >= atr_period:
        atr[atr_period - 1] = float(tr[:atr_period].mean())
        alpha = 1.0 / atr_period
        for i in range(atr_period, n):
            atr[i] = alpha * tr[i] + (1.0 - alpha) * atr[i - 1]

    sources = (o + h + l + c) * 0.25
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
    close = v['close']
    n = len(close)
    fast_p, slow_p = (5, 20) if seconds == 86400 else (20, 60)
    cols: dict[str, np.ndarray] = {k: v[k] for k in ('start', 'end', 'open', 'high', 'low', 'close')}
    for label, p in (('fast', fast_p), ('slow', slow_p)):
        out = np.full(n, np.nan)
        if n >= p:
            out[p - 1:] = np.convolve(close, np.ones(p) / p, mode='valid')
        cols[label] = out
    lag = np.r_[np.full(3, np.nan), cols['slow'][:-3]] if n >= 3 else np.full(n, np.nan)
    up = (close > cols['fast']) & (cols['fast'] > cols['slow']) & (cols['slow'] > lag)
    down = (close < cols['fast']) & (cols['fast'] < cols['slow']) & (cols['slow'] < lag)
    cols['MA'] = np.where(up, 1, np.where(down, -1, 0)).astype(np.int8)
    if seconds == 86400:
        return cols
    fb = [FactorBar(str(int(t)), float(h_), float(l_), float(c_), 0) for t, h_, l_, c_ in zip(v['end'], v['high'], v['low'], close)]
    tr = _true_ranges(fb)
    atr = np.asarray(_atr(fb, 14, tr), dtype=float)
    adx = np.asarray(_adx(fb, 14, tr), dtype=float)
    lookback = 24 if seconds == 3600 else 12
    delta = np.r_[np.full(lookback, np.nan), close[lookback:] - close[:-lookback]] if n > lookback else np.full(n, np.nan)
    path = np.full(n, np.nan)
    if n > lookback:
        path[lookback:] = np.convolve(np.abs(np.diff(close)), np.ones(lookback), mode='valid')
    er = np.divide(np.abs(delta), path, out=np.zeros(n), where=path > 0)
    cols['atr'] = atr
    cols['adx'] = adx
    cols['efficiency'] = er
    cols['MOM'] = np.where((delta > atr) & (er >= 0.25), 1, np.where((delta < -atr) & (er >= 0.25), -1, 0)).astype(np.int8)
    if 'state' in v:
        cols['Q'] = v['state']
    return cols


def _build_strategy_events(
    indicators: dict[int, dict[str, np.ndarray]],
    native: dict[int, dict[str, np.ndarray]],
    spec: dict[str, Any],
    w_start: int,
    w_end: int,
) -> tuple[np.ndarray, np.ndarray]:
    q_secs = spec['q_seconds']
    macd_sec = spec['macd_seconds']
    exit_sec = spec['exit_seconds']
    mode = spec['mode']

    parts = [np.array([w_start], dtype=np.int64)]
    for s in PERIODS:
        ends = indicators[s]['end']
        parts.append(ends[(ends >= w_start) & (ends < w_end)])
    timeline = np.unique(np.concatenate(parts))
    idx_map = {s: np.maximum(0, np.searchsorted(indicators[s]['end'], timeline, side='right') - 1) for s in PERIODS}

    l_cond = np.ones(len(timeline), dtype=np.bool_)
    s_cond = np.ones(len(timeline), dtype=np.bool_)
    for s in q_secs:
        st = indicators[s]['state'][idx_map[s]]
        l_cond &= (st == 1)
        s_cond &= (st == -1)
    dif = indicators[macd_sec]['dif'][idx_map[macd_sec]]
    l_cond &= (dif > 0)
    s_cond &= (dif < 0)

    l_ep = np.zeros(len(timeline), dtype=np.bool_)
    s_ep = np.zeros(len(timeline), dtype=np.bool_)
    if len(timeline) > 1:
        l_ep[1:] = l_cond[1:] & (~l_cond[:-1])
        s_ep[1:] = s_cond[1:] & (~s_cond[:-1])

    ex_ind = indicators[exit_sec]
    ex_idx = idx_map[exit_sec]
    ex_fresh = ex_ind['end'][ex_idx] == timeline
    ex_sig = np.where(ex_fresh, ex_ind['signal'][ex_idx], 0)

    ev_rows = []
    for k in range(1, len(timeline)):
        ts = int(timeline[k])
        cs = int(ex_sig[k])
        es = 1 if l_ep[k] else (-1 if s_ep[k] else 0)
        if mode == 1 and es == -1:
            es = 0
        elif mode == -1 and es == 1:
            es = 0
        if es != 0 or cs != 0:
            ev_rows.append((ts, es, cs, 1 if es != 0 else 0))

    if not ev_rows:
        return np.zeros((0, 4), dtype=np.int64), np.zeros(0, dtype=np.bool_)

    events = np.array(ev_rows, dtype=np.int64)
    regime = spec['regime']
    gate = np.ones(len(events), dtype=np.bool_)
    if regime == 'Q60':
        rv = native[3600]
        rix = np.maximum(0, np.searchsorted(rv['end'], events[:, 0], side='right') - 1)
        gate = (rv['Q'][rix] == events[:, 1])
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
) -> dict[str, Any]:
    """Strictly causal 1-minute pure-gold-points execution engine."""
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
    trail_tf = int(spec['trail_atr_tf'])  # 0 = 5mATR, 1 = 15mATR

    balance = INITIAL_BALANCE_CENTS
    peak_eq = INITIAL_BALANCE_CENTS
    dd_max = 0.0

    cum_pts_c = 0
    peak_pts_c = 0
    dd_pts_c = 0

    side = 0
    entry = 0
    entry_i = -1
    sl0 = 0
    stop_profit = 0
    mfe = 0
    trail_active = False

    cursor = 0
    n_events = len(events)

    def _close_trade(exit_idx: int, fill_price: int, reason_code: int) -> None:
        nonlocal balance, cum_pts_c, side
        pts_c = side * (fill_price - entry)
        pnl_c = pts_c * qty_oz
        cum_pts_c += pts_c
        balance += pnl_c
        exit_ts = int(times[exit_idx])
        entry_ts = int(times[entry_i])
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
            'initial_stop_usd': sl_pts,
            'mfe_usd': mfe_pts,
        })
        side = 0

    for i in range(n):
        o = int(ohlc_cents[i, 0])
        h = int(ohlc_cents[i, 1])
        l = int(ohlc_cents[i, 2])
        c = int(ohlc_cents[i, 3])

        # 1. Bar-open protective check
        if side != 0:
            quote = o - side * HALF_SPREAD_CENTS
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
                _close_trade(i, o - side * HALF_SPREAD_CENTS, 2)

            if (mode == 0 or mode == eside) and allowed and side == 0:
                quote = o + eside * HALF_SPREAD_CENTS
                raw_sl = int(math.ceil(sl_mult * float(features[i, 0])))
                sl = sl_min_c if raw_sl < sl_min_c else (sl_max_c if raw_sl > sl_max_c else raw_sl)
                if (balance - 2 * HALF_SPREAD_CENTS * qty_oz) * 500 >= quote * qty_oz:
                    side = eside
                    entry = quote
                    entry_i = i
                    sl0 = sl
                    stop_profit = -sl
                    mfe = 0
                    trail_active = False
            cursor += 1

        # 3. Intrabar protective check & causal protection update
        # When real second-level Bid/Ask ticks exist for this minute, replay them chronologically!
        if side != 0:
            ticks_here = minute_ticks.get(int(times[i])) if minute_ticks else None
            if ticks_here:
                trail_dist_c = int(math.ceil(trail_mult * float(features[i, 6 + trail_tf])))
                for _ts_ms, bid_c, ask_c in ticks_here:
                    exit_q = bid_c if side == 1 else ask_c
                    t_prof = side * (exit_q - entry)
                    if t_prof <= stop_profit:
                        r_code = 4 if stop_profit == -sl0 else (7 if trail_active else 9)
                        _close_trade(i, exit_q, r_code)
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
            else:
                adverse = (l if side == 1 else h) - side * HALF_SPREAD_CENTS
                favorable = (h if side == 1 else l) - side * HALF_SPREAD_CENTS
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
        float_pts_c = side * ((c - side * HALF_SPREAD_CENTS) - entry) if side != 0 else 0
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

    last_t = int(times[-1])
    last_c = int(ohlc_cents[-1, 3])
    last_atr5 = float(features[-1, 6])
    last_trail_atr = float(features[-1, 6 + trail_tf])
    raw_next_sl = int(math.ceil(sl_mult * last_atr5))
    planned_sl_c = max(sl_min_c, min(sl_max_c, raw_next_sl))
    planned_trail_c = int(math.ceil(trail_mult * last_trail_atr))
    trail_tf_lbl = '5mATR' if trail_tf == 0 else '15mATR'

    position = None
    if side != 0:
        cur_exit = last_c - side * HALF_SPREAD_CENTS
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
            'entry_ts': int(times[entry_i]),
            'entry_time_utc2': _fmt_ts(int(times[entry_i]), TZ2),
            'entry_time_bj': _fmt_ts(int(times[entry_i]), BJ),
            'holding_minutes': round((last_t - int(times[entry_i])) / 60.0, 1),
            'trail_active': bool(trail_active),
            'locked_points': lock_pts,
            'act_points': round(act_c / 100.0, 2),
            'mfe_usd': mfe_pts,
            'locked_profit_usd': lock_pts,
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
        'metrics': metrics,
        'risk_state': {
            'planned_next_sl_points': planned_sl_pts,
            'planned_next_lots': round(qty_oz / 100.0, 2),
            'trail_activation_points': act_pts,
            'current_trail_pullback_points': planned_trail_pts,
            'trail_rule_short': f'满15锁+3 · 满{act_pts:g}点回撤{trail_mult:g}×{trail_tf_lbl}({planned_trail_pts:.2f}点)',
            'day_consec_losses': 0,
            'breaker_limit': None,
            'daily_breaker_active': False,
            'cooldown_remaining_min': 0.0,
            'planned_next_sl_usd': planned_sl_pts,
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
) -> dict[str, Any]:
    eq = curve.astype(np.float64) / 100.0
    end_eq = float(eq[-1])
    end_bal = end_balance_cents / 100.0
    net_pnl = round(end_eq - 1000.0, 2)
    net_pts = round(end_points_cents / 100.0, 2)
    ret_pct = round(net_pnl / 10.0, 2)

    days = (times + 7200) // 86400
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


def _build_condition_checks(
    spec: dict[str, Any],
    indicators: dict[int, dict[str, np.ndarray]],
    native: dict[int, dict[str, np.ndarray]],
    risk_state: dict[str, Any],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    q_states = {s: int(indicators[s]['state'][-1]) for s in spec['q_seconds']}
    all_long = all(v == 1 for v in q_states.values())
    all_short = all(v == -1 for v in q_states.values())
    q_desc = ' / '.join(f"Q{s//60}={'BUY' if v==1 else ('SELL' if v==-1 else '无')}" for s, v in q_states.items())
    q_pass = all_long or all_short
    q_bias = 'LONG' if all_long else ('SHORT' if all_short else 'NEUTRAL')
    checks.append({'name': '多周期 Q-Trend 共振 (mult=0.8)', 'category': '入场', 'passed': q_pass, 'bias': q_bias, 'detail': q_desc})

    ms = spec['macd_seconds']
    dif = float(indicators[ms]['dif'][-1])
    m_pass = (dif > 0 and q_bias == 'LONG') or (dif < 0 and q_bias == 'SHORT') or (q_bias == 'NEUTRAL' and dif != 0)
    m_bias = 'LONG' if dif > 0 else ('SHORT' if dif < 0 else 'NEUTRAL')
    checks.append({
        'name': '1m MACD(8,21,5) DIF 方向',
        'category': '入场',
        'passed': m_pass,
        'bias': m_bias,
        'detail': f'当前 DIF = {dif:+.3f}（{"多头区" if dif > 0 else "空头区"}）',
    })

    rv = int(indicators[3600]['state'][-1])
    rb = 'LONG' if rv == 1 else ('SHORT' if rv == -1 else 'NEUTRAL')
    rp = rv != 0 and (q_bias == 'NEUTRAL' or rb == q_bias)
    checks.append({
        'name': '1H Q-Trend 顺势门控 (Q60)',
        'category': '顺势',
        'passed': rp,
        'bias': rb,
        'detail': f'当前 Q60 = {"BUY 多头" if rv == 1 else ("SELL 空头" if rv == -1 else "无")}',
    })

    atr5 = float(native[300]['atr'][-1])
    atr15 = float(native[900]['atr'][-1])
    sl_pts = risk_state['planned_next_sl_points']
    act_pts = risk_state['trail_activation_points']
    tr_pts = risk_state['current_trail_pullback_points']
    sl_min_pts = spec['sl_min_c'] / 100.0
    sl_max_pts = spec['sl_max_c'] / 100.0
    checks.append({
        'name': '3.0×5mATR14 动态点数初始止损',
        'category': '止损',
        'passed': True,
        'bias': 'NEUTRAL',
        'detail': f'当前 5mATR14 = {atr5:.2f} 点 → 下笔初始止损 = {sl_pts:.2f} 点（限 {sl_min_pts:.2f} ~ {sl_max_pts:.2f} 点）',
    })
    checks.append({
        'name': '中段保本 + 15mATR 动态点数回撤止盈',
        'category': '止盈',
        'passed': True,
        'bias': 'NEUTRAL',
        'detail': f'满 15 点锁 +3 点保本；满 {act_pts:g} 点后按 1.5×15mATR14 回撤追踪（当前回撤 = {tr_pts:.2f} 点，15mATR14={atr15:.2f} 点，不封顶）',
    })

    ex_st = int(indicators[1800]['state'][-1])
    checks.append({
        'name': '反向信号退出监控 (Q30)',
        'category': '退出',
        'passed': True,
        'bias': 'LONG' if ex_st == 1 else ('SHORT' if ex_st == -1 else 'NEUTRAL'),
        'detail': f'当前 Q30 = {"BUY" if ex_st == 1 else "SELL"}（出现新反向信号时强制平仓）',
    })
    return checks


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
    """Build intuitive signal-proximity radar showing how close we are to an entry or exit."""
    q60 = int(indicators[3600]['state'][-1])
    q30 = int(indicators[1800]['state'][-1])
    q15 = int(indicators[900]['state'][-1])
    q5 = int(indicators[300]['state'][-1])
    q1 = int(indicators[60]['state'][-1])
    dif1 = float(indicators[60]['dif'][-1])

    target_dir = q60 if q60 != 0 else (1 if dif1 >= 0 else -1)
    target_side = 'LONG' if target_dir == 1 else 'SHORT'
    side_cn = '做多' if target_dir == 1 else '做空'

    def _dist_hint(sec: int, st: int) -> str:
        if st == target_dir:
            return '已同向'
        ind = indicators[sec]
        up = float(ind['upper'][-1])
        lo = float(ind['lower'][-1])
        if target_dir == 1 and not math.isnan(up):
            gap = max(0.0, up - live_mid)
            return f'距翻多 +{gap:.1f}点'
        if target_dir == -1 and not math.isnan(lo):
            gap = max(0.0, live_mid - lo)
            return f'距翻空 -{gap:.1f}点'
        return '等待翻转'

    items = [
        {
            'key': 'Q60',
            'label': '1H 顺势 (Q60)',
            'passed': q60 != 0,
            'bias': 'LONG' if q60 == 1 else ('SHORT' if q60 == -1 else 'NEUTRAL'),
            'value': '多头' if q60 == 1 else ('空头' if q60 == -1 else '观望'),
            'hint': f'主方向：{side_cn}' if q60 != 0 else '无趋势',
        },
        {
            'key': 'Q15',
            'label': '15m Q-Trend',
            'passed': q15 == target_dir,
            'bias': 'LONG' if q15 == 1 else ('SHORT' if q15 == -1 else 'NEUTRAL'),
            'value': 'BUY' if q15 == 1 else ('SELL' if q15 == -1 else '无'),
            'hint': _dist_hint(900, q15),
        },
        {
            'key': 'Q5',
            'label': '5m Q-Trend',
            'passed': q5 == target_dir,
            'bias': 'LONG' if q5 == 1 else ('SHORT' if q5 == -1 else 'NEUTRAL'),
            'value': 'BUY' if q5 == 1 else ('SELL' if q5 == -1 else '无'),
            'hint': _dist_hint(300, q5),
        },
        {
            'key': 'Q1',
            'label': '1m Q-Trend',
            'passed': q1 == target_dir,
            'bias': 'LONG' if q1 == 1 else ('SHORT' if q1 == -1 else 'NEUTRAL'),
            'value': 'BUY' if q1 == 1 else ('SELL' if q1 == -1 else '无'),
            'hint': _dist_hint(60, q1),
        },
        {
            'key': 'MACD',
            'label': '1m MACD(8,21,5)',
            'passed': (dif1 > 0 and target_dir == 1) or (dif1 < 0 and target_dir == -1),
            'bias': 'LONG' if dif1 > 0 else ('SHORT' if dif1 < 0 else 'NEUTRAL'),
            'value': f'DIF {dif1:+.2f}',
            'hint': '已同向' if ((dif1 > 0 and target_dir == 1) or (dif1 < 0 and target_dir == -1)) else ('待翻正' if target_dir == 1 else '待翻负'),
        },
    ]

    matched = sum(1 for it in items if it['passed'])
    missing = [it['label'] for it in items if not it['passed']]

    if position is not None:
        mfe = float(position['mfe_points'])
        fl = float(position['floating_points'])
        p_side_cn = '持多' if position['side'] == 'LONG' else '持空'
        q30_ok = (position['side'] == 'LONG' and q30 == 1) or (position['side'] == 'SHORT' and q30 == -1)
        q30_txt = 'Q30仍顺向' if q30_ok else '留意Q30反向退出'
        if position['trail_active']:
            headline = f"{p_side_cn} · 15mATR追踪已激活（已锁 {position['locked_points']:+.1f}点 · 回撤 {risk_state['current_trail_pullback_points']:.1f}点 · {q30_txt}）"
            stage = 'HOLDING_TRAIL'
        elif float(position['locked_points']) > 0:
            rem_tr = max(0.0, 20.0 - mfe)
            headline = f"{p_side_cn} · 已锁 +3.0点保本 · 距 20点激活ATR追踪还差 {rem_tr:.1f}点（当前浮盈 {fl:+.1f}点）"
            stage = 'HOLDING_LOCKED'
        else:
            rem_be = max(0.0, 15.0 - mfe)
            headline = f"{p_side_cn} · 最高浮盈 +{mfe:.1f}点 · 距 15点保本锁+3还差 {rem_be:.1f}点（{q30_txt}）"
            stage = 'HOLDING_INIT'
    else:
        if matched == 5:
            stage = 'ALIGNED'
            headline = f"5/5 已全部共振（{side_cn}方向），等待下一次新共振脉冲或已处于顺势段"
        elif matched == 4:
            stage = 'NEAR_ENTRY'
            headline = f"4/5 临近{side_cn}触发 · 仅差 {missing[0]}（下笔止损 {risk_state['planned_next_sl_points']:.1f}点）"
        elif matched == 3:
            stage = 'BUILDING'
            headline = f"3/5 {side_cn}蓄势中 · 还差 {' + '.join(missing)}"
        else:
            stage = 'COUNTER_TREND'
            headline = f"{matched}/5 当前小周期与 1H {side_cn}大势反向，策略自动拦截逆势单"

    return {
        'stage': stage,
        'target_side': target_side,
        'matched': matched,
        'total': 5,
        'headline': headline,
        'items': items,
    }


def _resolve_window_start(period: str, window_days: int | None, min_ts: int, max_end: int) -> tuple[int, str, str]:
    if period in PERIOD_PRESETS:
        p = PERIOD_PRESETS[period]
        y, m, d = p['anchor_utc2']
        anchor = int(datetime(y, m, d, tzinfo=TZ2).timestamp())
        return max(min_ts + 300, anchor), period, p['label']
    days = window_days or 14
    cur_day_start = ((max_end + 7200) // 86400) * 86400 - 7200
    anchor = cur_day_start - days * 86400
    return max(min_ts + 300, anchor), f'd{days}', f'近 {days} 天'


class XauusdLiveService:
    """Thread-safe, read-only live XAUUSD single-strategy pure-points paper execution service."""

    def __init__(self, tick_feed: XauusdTickFeed | None = None) -> None:
        self._lock = threading.Lock()
        self._base_times: np.ndarray | None = None
        self._base_ohlc: np.ndarray | None = None
        self._mongo_uri: str | None = None
        self._tape_cache_ts: int = 0
        self._tape_cache_ind: tuple[np.ndarray, np.ndarray, str, dict[int, dict[str, np.ndarray]], dict[int, dict[str, np.ndarray]]] | None = None
        self._bundle_cache: dict[tuple[int, str], dict[str, Any]] = {}
        self._tick_feed = tick_feed or XauusdTickFeed()

    def _ensure_base_history(self) -> tuple[np.ndarray, np.ndarray]:
        if self._base_times is not None and self._base_ohlc is not None:
            return self._base_times, self._base_ohlc
        if HISTORY_TAPE_PATH.exists():
            with np.load(HISTORY_TAPE_PATH) as z:
                times = z['times']
                ohlc = z['ohlc']
            # Use full 2025-06+ tape so path-dependent Q-Trend(period=200) on 1H/4H matches 18M backtest parity
            self._base_times = times.astype(np.int64)
            self._base_ohlc = ohlc.astype(np.float64)
        else:
            self._base_times = np.zeros(0, dtype=np.int64)
            self._base_ohlc = np.zeros((0, 4), dtype=np.float64)
        return self._base_times, self._base_ohlc

    def _get_mongo_uri(self) -> str:
        if self._mongo_uri is None:
            vals = dotenv_values(READER_ENV_PATH)
            uri = vals.get('XAUUSD_READ_URI')
            if not uri:
                raise RuntimeError(f'Missing XAUUSD_READ_URI in {READER_ENV_PATH}')
            self._mongo_uri = uri
        return self._mongo_uri

    def _fetch_live_1m_tail(self, since_epoch: int) -> tuple[dict[int, tuple[float, float, float, float]], str]:
        client = MongoClient(
            self._get_mongo_uri(),
            tz_aware=True,
            serverSelectionTimeoutMS=4000,
            connectTimeoutMS=4000,
            socketTimeoutMS=6000,
            maxPoolSize=2,
            appname='stock-api-xauusd-readonly',
        )
        try:
            q: dict[str, Any] = {'period': '1m'}
            if since_epoch > 0:
                q['time'] = {'$gte': datetime.fromtimestamp(since_epoch, UTC)}
            docs = list(
                client.xauusd.candles.find(
                    q, {'_id': 0, 'time': 1, 'open': 1, 'high': 1, 'low': 1, 'close': 1}
                ).sort('time', 1).limit(40000).max_time_ms(5000)
            )
        finally:
            client.close()
        out: dict[int, tuple[float, float, float, float]] = {}
        for d in docs:
            ts = int(d['time'].timestamp()) - 60
            o, h, l, c = float(d['open']), float(d['high']), float(d['low']), float(d['close'])
            h = max(h, o, c)
            l = min(l, o, c)
            if l > 0:
                out[ts] = (o, h, l, c)
        return out, 'MongoDB 实时 1m + 本地历史预热'

    def _get_indicators(self) -> tuple[np.ndarray, np.ndarray, str, dict[int, dict[str, np.ndarray]], dict[int, dict[str, np.ndarray]]]:
        base_t, base_o = self._ensure_base_history()
        since = (int(base_t[-1]) - 7 * 86400) if len(base_t) else 0
        live_map, src_label = self._fetch_live_1m_tail(since)
        if not len(base_t) and not live_map:
            raise LookupError('MongoDB 中暂无 XAUUSD 1m 行情数据')

        latest_live = max(live_map.keys()) if live_map else int(base_t[-1])
        latest_ts = max(latest_live, int(base_t[-1]) if len(base_t) else 0)

        with self._lock:
            if self._tape_cache_ts == latest_ts and self._tape_cache_ind is not None:
                return self._tape_cache_ind

        merged: dict[int, tuple[float, float, float, float]] = {}
        for t, row in zip(base_t.tolist(), base_o.tolist()):
            merged[int(t)] = (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
        for t, row in live_map.items():
            merged[t] = row

        sorted_ts = sorted(merged.keys())
        times = np.array(sorted_ts, dtype=np.int64)
        ohlc = np.array([merged[t] for t in sorted_ts], dtype=np.float64)

        indicators: dict[int, dict[str, np.ndarray]] = {}
        for s in PERIODS:
            raw = _aggregate_bars(times, ohlc, s, offset_seconds=7200 if s == 14400 else 0)
            indicators[s] = _calc_qtrend_and_macd(raw, period=200, atr_period=14, mult=0.8, macd_fast=8, macd_slow=21, macd_sig=5)
        native: dict[int, dict[str, np.ndarray]] = {
            s: _calc_regime_cols(indicators[s], s) for s in (300, 900, 3600, 14400)
        }
        daily_raw = _aggregate_bars(times, ohlc, 86400, offset_seconds=7200)
        native[86400] = _calc_regime_cols(daily_raw, 86400)

        res = (times, ohlc, src_label, indicators, native)
        with self._lock:
            self._tape_cache_ts = int(times[-1])
            self._tape_cache_ind = res
            self._bundle_cache = {k: v for k, v in self._bundle_cache.items() if k[0] == int(times[-1])}
        return res

    def _compute_bundle(self, period: str = 'dec_live', window_days: int | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        times, ohlc, src_label, indicators, native = self._get_indicators()
        latest_ts = int(times[-1])
        w_end = latest_ts + 60
        w_start, p_key, p_label = _resolve_window_start(period, window_days, int(times[0]), w_end)

        with self._lock:
            cached = self._bundle_cache.get((latest_ts, p_key))
            if cached is not None:
                return cached

        mask = (times >= w_start) & (times < w_end)
        w_times = times[mask]
        w_ohlc_c = np.rint(ohlc[mask] * 100).astype(np.int64)

        w_feats = np.zeros((len(w_times), 12), dtype=np.float64)
        for closing, ev_t in enumerate((w_times, w_times + 60)):
            for col, s in enumerate((300, 900)):
                v = native[s]
                ix = np.maximum(0, np.searchsorted(v['end'], ev_t, side='right') - 1)
                w_feats[:, closing * 6 + col] = np.nan_to_num(v['atr'][ix], nan=3.0) * 100.0
                w_feats[:, closing * 6 + 2 + col] = np.nan_to_num(v['adx'][ix], nan=20.0)
                w_feats[:, closing * 6 + 4 + col] = np.nan_to_num(v['efficiency'][ix], nan=0.25)

        meta = STRATEGY_META[PRIMARY_STRATEGY_ID]
        events, gate = _build_strategy_events(indicators, native, meta['spec'], w_start, w_end)
        exec_idx = np.searchsorted(w_times, events[:, 0]) if len(events) else np.zeros(0, dtype=np.int64)

        minute_ticks = self._tick_feed.get_minute_tick_map(w_start)
        runs: dict[tuple[str, str], dict[str, Any]] = {}
        for sz_key, sz_cfg in SIZING_SPECS.items():
            runs[(PRIMARY_STRATEGY_ID, sz_key)] = _run_pure_points_paper_engine(
                w_times, w_ohlc_c, w_feats, events, exec_idx, gate, meta['spec'],
                qty_oz=int(sz_cfg['qty_oz']), sub_code=PRIMARY_STRATEGY_ID, sub_name=meta['short_name'],
                minute_ticks=minute_ticks,
            )

        q24_mask = times >= (latest_ts - 86400)
        q24_ohlc = ohlc[q24_mask]
        mid = float(ohlc[-1, 3])
        open_24h = float(q24_ohlc[0, 0])
        chg_24h = mid - open_24h
        quote = {
            'mid': round(mid, 2),
            'bid': round(mid - 0.25, 2),
            'ask': round(mid + 0.25, 2),
            'spread': 0.50,
            'open_24h': round(open_24h, 2),
            'high_24h': round(float(q24_ohlc[:, 1].max()), 2),
            'low_24h': round(float(q24_ohlc[:, 2].min()), 2),
            'change_24h_usd': round(chg_24h, 2),
            'change_24h_points': round(chg_24h, 2),
            'change_24h_pct': round(100.0 * chg_24h / open_24h, 2) if open_24h > 0 else 0.0,
            'm5_atr': round(float(native[300]['atr'][-1]), 2),
            'm15_atr': round(float(native[900]['atr'][-1]), 2),
            'm5_adx': round(float(native[300]['adx'][-1]), 1),
            'm15_adx': round(float(native[900]['adx'][-1]), 1),
            'm15_er': round(float(native[900]['efficiency'][-1]), 3),
        }

        signal_matrix = []
        for s in PERIODS:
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
            {'name': '1H Q趋势 (Q60)', 'state': _reg_label(int(indicators[3600]['state'][-1]))},
            {'name': '30m 退出趋势 (Q30)', 'state': _reg_label(int(indicators[1800]['state'][-1]))},
            {'name': '4H Q趋势 (Q240)', 'state': _reg_label(int(indicators[14400]['state'][-1]))},
            {'name': '日线均线 (MAD)', 'state': _reg_label(int(native[86400]['MA'][-1]))},
        ]

        bundle = {
            'latest_ts': latest_ts,
            'times': times,
            'ohlc': ohlc,
            'period_key': p_key,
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
            self._bundle_cache[(latest_ts, p_key)] = bundle
        return bundle

    def list_strategies(self, sizing: str = 'lot005', period: str = 'dec_live', window_days: int | None = None) -> dict[str, Any]:
        sz_key = _normalize_sizing(sizing)
        bundle = self._compute_bundle(period, window_days)
        meta = STRATEGY_META[PRIMARY_STRATEGY_ID]
        run = bundle['runs'][(PRIMARY_STRATEGY_ID, sz_key)]
        pos = run['position']
        return {
            'meta': self._build_meta(bundle),
            'quote': bundle['quote'],
            'strategies': [{
                'id': PRIMARY_STRATEGY_ID,
                'name': meta['name'],
                'short_name': meta['short_name'],
                'badge': meta['badge'],
                'mode': meta['mode'],
                'mode_label': meta['mode_label'],
                'summary': meta['summary'],
                'active_positions': 1 if pos else 0,
                'current_side': pos['side'] if pos else 'FLAT',
                'window_metrics': run['metrics'],
                'benchmark_18m': _benchmark_for_sizing(meta['base_18m'], sz_key),
            }],
        }

    def get_snapshot(
        self,
        strategy_id: str = PRIMARY_STRATEGY_ID,
        sizing: str = 'lot005',
        timeframe: str = '15m',
        bars: int = 1200,
        period: str = 'dec_live',
        window_days: int | None = None,
        focus_ts: int | None = None,
    ) -> dict[str, Any]:
        sid_norm = _normalize_strategy(strategy_id)
        sz_key = _normalize_sizing(sizing)
        if timeframe not in TF_MAP:
            raise ValueError(f'timeframe 仅支持 {", ".join(TF_MAP.keys())}')

        bundle = self._compute_bundle(period, window_days)
        meta_cfg = STRATEGY_META[sid_norm]
        run = bundle['runs'][(sid_norm, sz_key)]
        tf_sec = TF_MAP[timeframe]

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
            st = int(ind['state'][j])
            dif_v = float(ind['dif'][j])
            dea_v = float(ind['dea'][j])
            candles.append({
                'time': int(ind['start'][j]),
                'open': round(float(ind['open'][j]), 2),
                'high': round(float(ind['high'][j]), 2),
                'low': round(float(ind['low'][j]), 2),
                'close': round(float(ind['close'][j]), 2),
                'q_state': 'BUY' if st == 1 else ('SELL' if st == -1 else 'NONE'),
                'is_forming': False,
                'qt_mid': _safe_round(ind['m'][j], 2),
                'qt_upper': _safe_round(ind['upper'][j], 2),
                'qt_lower': _safe_round(ind['lower'][j], 2),
                'macd_dif': _safe_round(dif_v, 3),
                'macd_dea': _safe_round(dea_v, 3),
                'macd_hist': _safe_round(2.0 * (dif_v - dea_v), 3),
                'atr': _safe_round(ind['atr'][j], 2),
            })

        live_tick = self._tick_feed.get_latest_tick()
        live_ticks_tail = self._tick_feed.get_ticks_after(int(bundle['latest_ts']) + 60)

        if end_idx == n_ind and n_ind > 0:
            last_end = int(ind['end'][-1])
            last_q = candles[-1]['q_state'] if candles else 'NONE'
            forming = _build_forming_bar(
                bundle['times'], bundle['ohlc'], tf_sec, last_end, last_q, live_ticks=live_ticks_tail
            )
            if forming is not None:
                if candles:
                    prev_c = candles[-1]
                    for k_ind in ('qt_mid', 'qt_upper', 'qt_lower', 'macd_dif', 'macd_dea', 'macd_hist', 'atr'):
                        forming[k_ind] = prev_c.get(k_ind)
                candles.append(forming)

        chart_min_ts = candles[0]['time'] if candles else 0
        chart_max_ts = candles[-1]['time'] if candles else 0
        offset = 7200 if tf_sec == 14400 else 0

        def _align_bar_time(ts: int) -> int:
            return ((ts + offset) // tf_sec) * tf_sec - offset

        markers = []
        for tr in run['trades']:
            et = _align_bar_time(tr['entry_ts'])
            xt = _align_bar_time(tr['exit_ts'])
            if chart_min_ts <= et <= chart_max_ts:
                markers.append({
                    'time': et,
                    'trade_uid': tr['trade_uid'],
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

        cond_checks = _build_condition_checks(
            meta_cfg['spec'], bundle['indicators'], bundle['native'], run['risk_state']
        )
        if pos is not None:
            status = 'HOLDING_LONG' if pos['side'] == 'LONG' else 'HOLDING_SHORT'
            status_label = f"模拟持{'多' if pos['side'] == 'LONG' else '空'} {pos['lots']} 手（{'15mATR 动态回撤追踪已激活' if pos['trail_active'] else ('中段 +3 点保本已激活' if pos['locked_points'] > 0 else '初始 3×5mATR 点数止损保护中')}）"
        else:
            trend_ok = all(c['passed'] for c in cond_checks if c['category'] == '顺势')
            status = 'FLAT_READY' if trend_ok else 'FLAT_FILTERED'
            status_label = '空仓待机（1H 顺势已就绪，等待 Q1+Q5+Q15+MACD 新共振入场）' if trend_ok else '空仓观望（当前小周期与 1H 大势反向，拦截逆势单）'

        bm = _benchmark_for_sizing(meta_cfg['base_18m'], sz_key)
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
            'sharpe_18m': bm['sharpe'],
            'points_18m': bm['net_points'],
        }]

        quote_out, pos_out, metrics_out = self._apply_live_tick_overlay(
            bundle['quote'], pos, run['metrics'], sz_key, live_tick
        )
        strategy_cards[0]['window_points'] = metrics_out['net_points']
        strategy_cards[0]['window_pnl'] = metrics_out['net_pnl']
        proximity = _build_signal_proximity(bundle['indicators'], float(quote_out['mid']), pos_out, run['risk_state'])

        return {
            'meta': self._build_meta(bundle, live_tick),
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
                'benchmark_18m': bm,
            },
            'strategy_cards': strategy_cards,
            'signal_matrix': bundle['signal_matrix'],
            'regime_states': bundle['regime_states'],
            'condition_checks': cond_checks,
            'signal_proximity': proximity,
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
            'trades': list(reversed(run['trades'][-250:])),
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
            quote_out['tick_source'] = 'MongoDB 1m'
            return quote_out, pos_out, metrics_out

        mid = float(live_tick['mid'])
        bid = float(live_tick['bid'])
        ask = float(live_tick['ask'])
        spread = float(live_tick['spread'])
        open_24h = float(quote_out['open_24h'])
        chg_24h = mid - open_24h
        quote_out.update({
            'mid': round(mid, 2),
            'bid': round(bid, 2),
            'ask': round(ask, 2),
            'spread': round(spread, 2),
            'high_24h': round(max(float(quote_out['high_24h']), mid), 2),
            'low_24h': round(min(float(quote_out['low_24h']), mid), 2),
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
                pos_out['mfe_usd'] = new_fl_pts
            pos_out['holding_minutes'] = round(max(float(pos_out['holding_minutes']), (live_tick['ts'] - int(pos_out['entry_ts'])) / 60.0), 1)

            metrics_out['net_points'] = round(float(metrics_out['net_points']) + delta_pts, 2)
            metrics_out['net_pnl'] = round(float(metrics_out['net_pnl']) + delta_usd, 2)
            metrics_out['equity'] = round(float(metrics_out['equity']) + delta_usd, 2)
            metrics_out['ret_pct'] = round(float(metrics_out['net_pnl']) / 10.0, 2)

        return quote_out, pos_out, metrics_out

    def get_live_tick(
        self,
        sizing: str = 'lot005',
        timeframe: str = '15m',
        period: str = 'dec_live',
        window_days: int | None = None,
    ) -> dict[str, Any]:
        """Ultra-lightweight (<5ms) second-level quote, forming candle, and live floating PnL endpoint."""
        sz_key = _normalize_sizing(sizing)
        if timeframe not in TF_MAP:
            raise ValueError(f'timeframe 仅支持 {", ".join(TF_MAP.keys())}')

        # Prefer already-cached bundle so 1.5s polling never triggers MongoDB/indicator recompute
        bundle = None
        with self._lock:
            if self._tape_cache_ts > 0:
                p_key = period if period in PERIOD_PRESETS else f'd{window_days or 14}'
                bundle = self._bundle_cache.get((self._tape_cache_ts, p_key))
        if bundle is None:
            bundle = self._compute_bundle(period, window_days)

        live_tick = self._tick_feed.get_latest_tick()
        live_ticks_tail = self._tick_feed.get_ticks_after(int(bundle['latest_ts']) + 60)
        run = bundle['runs'][(PRIMARY_STRATEGY_ID, sz_key)]
        quote_out, pos_out, metrics_out = self._apply_live_tick_overlay(
            bundle['quote'], run['position'], run['metrics'], sz_key, live_tick
        )

        tf_sec = TF_MAP[timeframe]
        ind = bundle['indicators'][tf_sec]
        forming = None
        if len(ind['end']) > 0:
            last_st = int(ind['state'][-1])
            last_q = 'BUY' if last_st == 1 else ('SELL' if last_st == -1 else 'NONE')
            forming = _build_forming_bar(
                bundle['times'], bundle['ohlc'], tf_sec, int(ind['end'][-1]), last_q, live_ticks=live_ticks_tail
            )
            if forming is not None:
                dif_v = float(ind['dif'][-1])
                dea_v = float(ind['dea'][-1])
                forming['qt_mid'] = _safe_round(ind['m'][-1], 2)
                forming['qt_upper'] = _safe_round(ind['upper'][-1], 2)
                forming['qt_lower'] = _safe_round(ind['lower'][-1], 2)
                forming['macd_dif'] = _safe_round(dif_v, 3)
                forming['macd_dea'] = _safe_round(dea_v, 3)
                forming['macd_hist'] = _safe_round(2.0 * (dif_v - dea_v), 3)
                forming['atr'] = _safe_round(ind['atr'][-1], 2)

        meta = self._build_meta(bundle, live_tick)
        proximity = _build_signal_proximity(bundle['indicators'], float(quote_out['mid']), pos_out, run['risk_state'])
        return {
            'meta': {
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
            'position': pos_out,
            'metrics': {
                'net_points': metrics_out['net_points'],
                'net_pnl': metrics_out['net_pnl'],
                'equity': metrics_out['equity'],
                'ret_pct': metrics_out['ret_pct'],
            },
            'forming_candle': forming,
            'signal_proximity': proximity,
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
            spread_pts = 0.50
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
            'execution_mode': 'PAPER_SIMULATION',
        }
