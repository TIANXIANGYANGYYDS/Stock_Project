"""Read-only live XAUUSD multi-timeframe signal & paper-execution service.

- Completed bars only for causal Q-Trend / MACD / ATR / Regime calculation (zero intrabar repaint).
- Appends real-time forming candle (aggregated from latest 1m bars) to 5m/15m/30m/1h/4h chart data so the rightmost bar moves live with current price.
- Fixed calendar-anchored paper windows (e.g. 2026-12-01 live start, 2026-11-01, 2026-07-01) so account PnL never drifts intrabar when flat.
- Supports focus_ts windowing so clicking any historical trade locates its exact candles even on 1m timeframe.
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

HALF_SPREAD_CENTS = 25  # 0.50 USD/oz total spread
INITIAL_BALANCE_CENTS = 100000  # $1,000.00

HISTORY_TAPE_PATH = Path('/home/txy/Documents/Codex/2026-12-03/stock-xauusd/work/xau-long-study/tape-1m-202506-20261208.npz')
READER_ENV_PATH = Path.home() / '.config/xauusd/reader.env'

STRATEGY_META: dict[str, dict[str, Any]] = {
    'H_BI_OPT': {
        'id': 'H_BI_OPT',
        'name': '双向顺4H动量·优化版',
        'short_name': 'H_BI 双向4H动量',
        'badge': '主推单策略',
        'mode': 'BI',
        'mode_label': '多空双向',
        'summary': '18个月牛熊通吃，抗双倍点差，自带4H动量多空自动切换与ATR追踪止盈。',
        'rules': [
            '入场：Q1 + Q5 + Q15 + Q240 方向一致，且 4H MACD DIF 同向 + 4H 动量同向',
            '过滤：5m ATR14 ∈ [2, 10] 美元；止损后冷却 30 分钟；日内连亏 3 笔熔断',
            '时间止损：持仓 ≥ 120 分钟且最大浮盈 < 4 美元且当前浮亏时平仓',
            '动态保护：初始止损 clip(2.5×M5_ATR14, 5, 15) 美元；浮盈 ≥ 10 美元后启动 M5_ATR×2.0 移动止盈（不封顶）；Q60 出现新反向信号平仓',
        ],
        'benchmark_18m': {
            'fixed05': {'net_pnl': 5962.90, 'max_dd_pct': 29.61, 'sharpe': 2.30, 'sortino': 5.01, 'win_rate': 49.78, 'avg_hold_min': 138.8, 'win_months': '14/19'},
            'eq25': {'net_pnl': 2451.22, 'max_dd_pct': 18.23, 'sharpe': 2.36, 'sortino': 5.01, 'win_rate': 49.78, 'avg_hold_min': 138.8, 'win_months': '14/19'},
        },
        'spec': {
            'mode': 0,
            'q_seconds': (60, 300, 900, 14400),
            'macd_seconds': 14400,
            'exit_seconds': 3600,
            'regime': 'MOM240',
            'chop_mode': 5,
            'htf_mode': 0,
            'session_mode': 0,
            'guard_mode': 5,
            'time_stop_mode': 2,
            'exit_cfg': (0, 2.5, 1500, 0, 0.0, 0, 3, 1000, 2.0, 0),
        },
    },
    'B_BI_OPT': {
        'id': 'B_BI_OPT',
        'name': '双向顺日均线·低回撤版',
        'short_name': 'B_BI 双向日均线',
        'badge': '极简低回撤',
        'mode': 'BI',
        'mode_label': '多空双向',
        'summary': '低频高质量交易，18个月仅375笔，等风险最大回撤14.7%，极度省点差。',
        'rules': [
            '入场：Q5 + Q240 方向一致，且 4H MACD DIF 同向 + 日线均线趋势(SMA5/SMA20)同向',
            '过滤：5m ATR14 ∈ [2, 10] 美元；Q30 同向共振；日内连亏 2 笔熔断',
            '动态保护：初始止损 clip(2.5×M5_ATR14, 5, 15) 美元；浮盈 ≥ 15 美元后锁住最高浮盈 25%；硬止盈 25 美元；Q15 出现新反向信号平仓',
        ],
        'benchmark_18m': {
            'fixed05': {'net_pnl': 2923.00, 'max_dd_pct': 24.21, 'sharpe': 1.95, 'sortino': 4.20, 'win_rate': 44.80, 'avg_hold_min': 143.0, 'win_months': '10/19'},
            'eq25': {'net_pnl': 1234.51, 'max_dd_pct': 14.71, 'sharpe': 1.83, 'sortino': 4.20, 'win_rate': 44.80, 'avg_hold_min': 143.0, 'win_months': '10/19'},
        },
        'spec': {
            'mode': 0,
            'q_seconds': (300, 14400),
            'macd_seconds': 14400,
            'exit_seconds': 900,
            'regime': 'MAD',
            'chop_mode': 5,
            'htf_mode': 1,
            'session_mode': 0,
            'guard_mode': 3,
            'time_stop_mode': 0,
            'exit_cfg': (0, 2.5, 1500, 0, 0.0, 0, 2, 1500, 25.0, 2500),
        },
    },
    'A_S_OPT': {
        'id': 'A_S_OPT',
        'name': '主线只做空·优化版',
        'short_name': 'A_S 主线做空',
        'badge': '抗点差空头',
        'mode': 'S',
        'mode_label': '只做空',
        'summary': '原Q1+Q5+Q15/M1空头主线全面升级：Q60共振+效率过滤+ATR追踪，抗双倍点差。',
        'rules': [
            '入场：只做空，Q1 + Q5 + Q15 同为 SELL 且 1m MACD DIF < 0',
            '过滤：M15 效率比 ER ≥ 0.25；Q60 同向共振(SELL)；活跃时段(06–21 UTC+2)；日内连亏 2 笔熔断',
            '动态保护：初始止损 clip(2.5×M5_ATR14, 5, 15) 美元；浮盈 ≥ 10 美元后 M5_ATR×2.0 移动止盈（不封顶）；Q30 新 BUY 平仓',
        ],
        'benchmark_18m': {
            'fixed05': {'net_pnl': 6011.00, 'max_dd_pct': 41.03, 'sharpe': 1.94, 'sortino': 5.08, 'win_rate': 46.92, 'avg_hold_min': 88.6, 'win_months': '10/19'},
            'eq25': {'net_pnl': 1640.75, 'max_dd_pct': 34.29, 'sharpe': 1.64, 'sortino': 5.08, 'win_rate': 46.92, 'avg_hold_min': 88.6, 'win_months': '10/19'},
        },
        'spec': {
            'mode': -1,
            'q_seconds': (60, 300, 900),
            'macd_seconds': 60,
            'exit_seconds': 1800,
            'regime': 'NONE',
            'chop_mode': 3,
            'htf_mode': 2,
            'session_mode': 2,
            'guard_mode': 3,
            'time_stop_mode': 0,
            'exit_cfg': (0, 2.5, 1500, 0, 0.0, 0, 3, 1000, 2.0, 0),
        },
    },
    'PORT_ALL_4WAY': {
        'id': 'PORT_ALL_4WAY',
        'name': '全天候四策略等风险组合',
        'short_name': '4策略全天候组合',
        'badge': '稳健首选',
        'mode': 'PORT',
        'mode_label': '多空组合',
        'summary': '25% A_S(空) + 25% H_L(多) + 25% H_BI(双向) + 25% A_BI(双向) 独立子仓运行，夏普2.73、18个月回撤仅17.5%。',
        'rules': [
            '组合配置：4 个子策略各分配 25% 资金权重，各自独立开平仓与动态止损追踪',
            '子策略1 (25%)：A_S_OPT 只做空（Q1+5+15/M1 + Q60共振 + M15_ER≥0.25 + 活跃时段 + E11）',
            '子策略2 (25%)：H_L_OPT 只做多（Q1+5+15+240/M240 + 4H动量 + M5_ATR[2,10] + 分批/追踪E08）',
            '子策略3 (25%)：H_BI_OPT 双向顺4H动量（E11 不封顶追踪）',
            '子策略4 (25%)：A_BI_OPT 双向短线趋势（Q1+5+15/M1 + Q60共振 + M15_ER≥0.25 + E11）',
        ],
        'benchmark_18m': {
            'fixed05': {'net_pnl': 5820.00, 'max_dd_pct': 27.50, 'sharpe': 2.65, 'sortino': 5.45, 'win_rate': 47.20, 'avg_hold_min': 142.0, 'win_months': '15/19'},
            'eq25': {'net_pnl': 2228.25, 'max_dd_pct': 17.46, 'sharpe': 2.73, 'sortino': 5.58, 'win_rate': 47.20, 'avg_hold_min': 142.0, 'win_months': '15/19'},
        },
        'members': [
            ('A_S_OPT', 0.25),
            ('H_L_OPT', 0.25),
            ('H_BI_OPT', 0.25),
            ('A_BI_OPT', 0.25),
        ],
    },
}

INTERNAL_SUB_SPECS: dict[str, dict[str, Any]] = {
    'H_L_OPT': {
        'name': 'H_L 只做多(4H动量)',
        'mode_label': '只做多',
        'mode': 1,
        'q_seconds': (60, 300, 900, 14400),
        'macd_seconds': 14400,
        'exit_seconds': 3600,
        'regime': 'MOM240',
        'chop_mode': 5,
        'htf_mode': 0,
        'session_mode': 0,
        'guard_mode': 1,
        'time_stop_mode': 2,
        'exit_cfg': (0, 2.5, 1500, 1200, 0.5, 100, 2, 1500, 40.0, 0),
    },
    'A_BI_OPT': {
        'name': 'A_BI 双向短线',
        'mode_label': '多空双向',
        'mode': 0,
        'q_seconds': (60, 300, 900),
        'macd_seconds': 60,
        'exit_seconds': 1800,
        'regime': 'NONE',
        'chop_mode': 3,
        'htf_mode': 2,
        'session_mode': 0,
        'guard_mode': 5,
        'time_stop_mode': 0,
        'exit_cfg': (0, 2.5, 1500, 0, 0.0, 0, 3, 1000, 2.0, 0),
    },
}

REASON_LABELS = {
    0: '初始止损(首价越过)',
    1: '固定止盈(首价达标)',
    2: '退出周期反向信号',
    4: '初始止损(分钟内触价)',
    5: '固定止盈(分钟内触价)',
    6: '动态保护止盈/保本(首价)',
    7: '动态保护止盈/保本(触价)',
    8: '时间止损(动能停滞)',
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


def _build_forming_bar(times: np.ndarray, ohlc: np.ndarray, seconds: int, last_completed_end: int, last_q_state: str) -> dict[str, Any] | None:
    """Aggregate any 1m bars in the currently in-progress bucket (>= last_completed_end) for live chart display."""
    if seconds <= 60 or len(times) == 0:
        return None
    offset = 7200 if seconds == 14400 else 0
    latest_ts = int(times[-1])
    cur_bucket_start = ((latest_ts + offset) // seconds) * seconds - offset
    if cur_bucket_start < last_completed_end:
        return None
    idx = np.searchsorted(times, cur_bucket_start, side='left')
    if idx >= len(times):
        return None
    seg = ohlc[idx:]
    return {
        'time': int(cur_bucket_start),
        'open': round(float(seg[0, 0]), 2),
        'high': round(float(seg[:, 1].max()), 2),
        'low': round(float(seg[:, 2].min()), 2),
        'close': round(float(seg[-1, 3]), 2),
        'q_state': last_q_state,
        'is_forming': True,
        'minute_count': int(len(seg)),
    }


def _calc_qtrend_and_macd(bars: dict[str, np.ndarray], period: int = 200, atr_period: int = 14, mult: float = 0.8) -> dict[str, np.ndarray]:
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
        last_m = m
        last_state = cur_state

    fast = np.empty(n, dtype=np.float64)
    slow = np.empty(n, dtype=np.float64)
    dif = np.empty(n, dtype=np.float64)
    dea = np.empty(n, dtype=np.float64)
    af, as_, ad = 2.0 / 13.0, 2.0 / 27.0, 2.0 / 10.0
    if n > 0:
        fast[0] = slow[0] = c[0]
        dif[0] = 0.0
        dea[0] = 0.0
        for i in range(1, n):
            fast[i] = fast[i - 1] + af * (c[i] - fast[i - 1])
            slow[i] = slow[i - 1] + as_ * (c[i] - slow[i - 1])
            dif[i] = fast[i] - slow[i]
            dea[i] = dea[i - 1] + ad * (dif[i] - dea[i - 1])

    return {**bars, 'state': state, 'signal': signal, 'dif': dif, 'dea': dea}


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
    if regime != 'NONE':
        reg_map = {'MOM240': (14400, 'MOM'), 'MAD': (86400, 'MA'), 'MA60': (3600, 'MA'), 'Q240': (14400, 'Q')}
        rs, rcol = reg_map[regime]
        rv = native[rs]
        rix = np.maximum(0, np.searchsorted(rv['end'], events[:, 0], side='right') - 1)
        gate = (rv[rcol][rix] == events[:, 1])
    return events, gate


def _check_filters(feat_row: np.ndarray, htf_row: np.ndarray, ts: int, eside: int, spec: dict[str, Any]) -> bool:
    chop_mode = spec['chop_mode']
    if chop_mode == 3 and feat_row[5] < 0.25:
        return False
    if chop_mode == 5 and not (200.0 <= feat_row[0] <= 1000.0):
        return False
    htf_mode = spec['htf_mode']
    if htf_mode == 1 and htf_row[0] != eside:
        return False
    if htf_mode == 2 and htf_row[1] != eside:
        return False
    sess = spec['session_mode']
    if sess == 2:
        hour = ((ts + 7200) // 3600) % 24
        if not (6 <= hour < 21):
            return False
    return True


def _run_paper_engine(
    times: np.ndarray,
    ohlc_cents: np.ndarray,
    features: np.ndarray,
    htf_states: np.ndarray,
    events: np.ndarray,
    execution: np.ndarray,
    gate: np.ndarray,
    spec: dict[str, Any],
    risk_sizing: bool,
    sub_code: str = '',
    sub_name: str = '',
) -> dict[str, Any]:
    n = len(times)
    curve = np.empty(n, dtype=np.int64)
    balance_curve = np.empty(n, dtype=np.int64)
    trades: list[dict[str, Any]] = []

    mode = spec['mode']
    guard_mode = spec['guard_mode']
    time_stop_mode = spec['time_stop_mode']
    (stop_cents_cfg, stop_atr_mult, stop_atr_max, partial_tp_cfg, partial_pct,
     partial_be_cfg, trail_kind, trail_act_cfg, trail_param, target_cfg) = spec['exit_cfg']

    balance = INITIAL_BALANCE_CENTS
    peak = INITIAL_BALANCE_CENTS
    dd_max = 0.0

    side = 0
    entry = 0
    entry_i = -1
    qty = 0
    init_qty = 0
    sl0 = 0
    stop_profit = 0
    target = 0
    mfe = 0
    partial_done = False
    trail_active = False
    trade_realized_pnl = 0

    cursor = 0
    cooldown_until = 0
    cur_day = -1
    day_consec_losses = 0
    n_events = len(events)

    def _close_trade(exit_idx: int, fill_price: int, reason_code: int) -> None:
        nonlocal balance, side, day_consec_losses, cooldown_until
        pnl = side * (fill_price - entry) * qty
        balance += pnl
        total_pnl = trade_realized_pnl + pnl
        exit_ts = int(times[exit_idx])
        entry_ts = int(times[entry_i])
        hold_min = round((exit_ts - entry_ts) / 60.0, 1)
        tid = len(trades) + 1
        trades.append({
            'id': tid,
            'trade_uid': f'{sub_code}-{entry_ts}-{tid}',
            'sub_strategy': sub_name,
            'side': 'LONG' if side == 1 else 'SHORT',
            'lots': round(init_qty / 100.0, 2),
            'entry_ts': entry_ts,
            'exit_ts': exit_ts,
            'entry_time_utc2': _fmt_ts(entry_ts, TZ2),
            'entry_time_bj': _fmt_ts(entry_ts, BJ),
            'exit_time_utc2': _fmt_ts(exit_ts, TZ2),
            'exit_time_bj': _fmt_ts(exit_ts, BJ),
            'entry_price': round(entry / 100.0, 2),
            'exit_price': round(fill_price / 100.0, 2),
            'initial_stop_price': round((entry - side * sl0) / 100.0, 2),
            'pnl_usd': round(total_pnl / 100.0, 2),
            'holding_min': hold_min,
            'reason': REASON_LABELS.get(reason_code, '平仓'),
            'initial_stop_usd': round(sl0 / 100.0, 2),
            'mfe_usd': round(mfe / 100.0, 2),
        })
        if total_pnl > 0:
            day_consec_losses = 0
        elif total_pnl < 0:
            day_consec_losses += 1
            if guard_mode in (1, 5):
                cooldown_until = exit_ts + 1800
            elif guard_mode == 2:
                cooldown_until = exit_ts + 3600
        side = 0

    for i in range(n):
        o = int(ohlc_cents[i, 0])
        h = int(ohlc_cents[i, 1])
        l = int(ohlc_cents[i, 2])
        c = int(ohlc_cents[i, 3])
        t = int(times[i])
        day = (t + 7200) // 86400
        if day != cur_day:
            cur_day = day
            day_consec_losses = 0

        if side != 0:
            quote = o - side * HALF_SPREAD_CENTS
            profit = side * (quote - entry)
            if profit > mfe:
                mfe = profit
            if profit <= stop_profit:
                _close_trade(i, quote, 0 if stop_profit == -sl0 else 6)
            elif target > 0 and profit >= target:
                _close_trade(i, entry + side * target, 1)
            elif partial_tp_cfg > 0 and (not partial_done) and qty >= 2 and profit >= partial_tp_cfg:
                pqty = max(1, min(qty - 1, int(math.floor(qty * partial_pct + 1e-9))))
                pfill = entry + side * partial_tp_cfg
                ppnl = side * (pfill - entry) * pqty
                balance += ppnl
                trade_realized_pnl += ppnl
                qty -= pqty
                partial_done = True
                if partial_be_cfg > stop_profit:
                    stop_profit = partial_be_cfg

        while cursor < n_events and int(execution[cursor]) <= i:
            eside = int(events[cursor, 1])
            close_side = int(events[cursor, 2])
            allowed = (int(events[cursor, 3]) != 0) and bool(gate[cursor])

            if side != 0 and close_side != 0 and side != close_side:
                _close_trade(i, o - side * HALF_SPREAD_CENTS, 2)

            if (mode == 0 or mode == eside) and allowed and side == 0:
                ok = _check_filters(features[i], htf_states[i], t, eside, spec)
                if ok and guard_mode > 0:
                    if guard_mode in (1, 2, 5) and t < cooldown_until:
                        ok = False
                    elif guard_mode == 3 and day_consec_losses >= 2:
                        ok = False
                    elif guard_mode in (4, 5) and day_consec_losses >= 3:
                        ok = False
                if ok:
                    quote = o + eside * HALF_SPREAD_CENTS
                    if stop_cents_cfg > 0:
                        sl = int(stop_cents_cfg)
                    else:
                        sl = min(int(stop_atr_max), max(500, int(math.ceil(stop_atr_mult * float(features[i, 0])))))
                    quantity = min(5, max(1, 2500 // sl)) if risk_sizing else 5
                    if (balance - 2 * HALF_SPREAD_CENTS * quantity) * 500 >= quote * quantity:
                        side = eside
                        entry = quote
                        entry_i = i
                        qty = quantity
                        init_qty = quantity
                        sl0 = sl
                        stop_profit = -sl
                        target = int(target_cfg)
                        mfe = 0
                        partial_done = False
                        trail_active = False
                        trade_realized_pnl = 0
            cursor += 1

        if side != 0:
            adverse = (l if side == 1 else h) - side * HALF_SPREAD_CENTS
            favorable = (h if side == 1 else l) - side * HALF_SPREAD_CENTS
            worst = side * (adverse - entry)
            best = side * (favorable - entry)
            if worst <= stop_profit:
                _close_trade(i, entry + side * stop_profit, 4 if stop_profit == -sl0 else 7)
            elif target > 0 and best >= target:
                _close_trade(i, entry + side * target, 5)
            else:
                if best > mfe:
                    mfe = best
                if partial_tp_cfg > 0 and (not partial_done) and qty >= 2 and best >= partial_tp_cfg:
                    pqty = max(1, min(qty - 1, int(math.floor(qty * partial_pct + 1e-9))))
                    pfill = entry + side * partial_tp_cfg
                    ppnl = side * (pfill - entry) * pqty
                    balance += ppnl
                    trade_realized_pnl += ppnl
                    qty -= pqty
                    partial_done = True
                    if partial_be_cfg > stop_profit:
                        stop_profit = partial_be_cfg
                if trail_kind > 0 and mfe >= trail_act_cfg:
                    trail_active = True
                if trail_active:
                    cand = stop_profit
                    if trail_kind == 2:
                        cand = int(math.floor(mfe * trail_param / 100.0))
                    elif trail_kind == 3:
                        cand = mfe - int(math.ceil(trail_param * float(features[i, 6])))
                    if cand > stop_profit:
                        stop_profit = cand
                if time_stop_mode == 2:
                    held_min = (t - int(times[entry_i])) / 60.0
                    close_q = c - side * HALF_SPREAD_CENTS
                    if held_min >= 120.0 and mfe < 400 and side * (close_q - entry) < 0:
                        _close_trade(i, close_q, 8)

        eq = balance + (side * ((c - side * HALF_SPREAD_CENTS) - entry) * qty if side != 0 else 0)
        if eq > peak:
            peak = eq
        cur_dd = 1.0 - eq / peak if peak > 0 else 0.0
        if cur_dd > dd_max:
            dd_max = cur_dd
        curve[i] = eq
        balance_curve[i] = balance

    last_t = int(times[-1])
    last_c = int(ohlc_cents[-1, 3])
    last_atr5 = float(features[-1, 6])
    planned_sl = int(stop_cents_cfg) if stop_cents_cfg > 0 else min(int(stop_atr_max), max(500, int(math.ceil(stop_atr_mult * last_atr5))))
    planned_qty = min(5, max(1, 2500 // planned_sl)) if risk_sizing else 5

    position = None
    if side != 0:
        cur_exit = last_c - side * HALF_SPREAD_CENTS
        float_pnl = (trade_realized_pnl + side * (cur_exit - entry) * qty) / 100.0
        position = {
            'side': 'LONG' if side == 1 else 'SHORT',
            'lots': round(qty / 100.0, 2),
            'qty_oz': int(qty),
            'entry_price': round(entry / 100.0, 2),
            'current_exit_quote': round(cur_exit / 100.0, 2),
            'initial_stop_price': round((entry - side * sl0) / 100.0, 2),
            'current_stop_price': round((entry + side * stop_profit) / 100.0, 2),
            'target_price': round((entry + side * target) / 100.0, 2) if target > 0 else None,
            'mfe_usd': round(mfe / 100.0, 2),
            'floating_pnl_usd': round(float_pnl, 2),
            'entry_ts': int(times[entry_i]),
            'entry_time_utc2': _fmt_ts(int(times[entry_i]), TZ2),
            'entry_time_bj': _fmt_ts(int(times[entry_i]), BJ),
            'holding_minutes': round((last_t - int(times[entry_i])) / 60.0, 1),
            'trail_active': bool(trail_active or partial_done),
            'locked_profit_usd': round(stop_profit / 100.0, 2),
        }

    cooldown_rem = max(0.0, round((cooldown_until - last_t) / 60.0, 1)) if guard_mode in (1, 2, 5) else 0.0
    breaker_limit = 2 if guard_mode == 3 else (3 if guard_mode in (4, 5) else 999)
    breaker_active = day_consec_losses >= breaker_limit

    metrics = _compute_metrics(times, curve, balance_curve[-1], trades, dd_max * 100.0)
    return {
        'curve': curve,
        'balance_curve': balance_curve,
        'trades': trades,
        'position': position,
        'metrics': metrics,
        'risk_state': {
            'day_consec_losses': int(day_consec_losses),
            'breaker_limit': breaker_limit if breaker_limit < 999 else None,
            'daily_breaker_active': bool(breaker_active),
            'cooldown_remaining_min': cooldown_rem,
            'planned_next_sl_usd': round(planned_sl / 100.0, 2),
            'planned_next_lots': round(planned_qty / 100.0, 2),
        },
    }


def _compute_metrics(times: np.ndarray, curve: np.ndarray, end_balance_cents: int, trades: list[dict[str, Any]], dd_pct: float) -> dict[str, Any]:
    eq = curve.astype(np.float64) / 100.0
    end_eq = float(eq[-1])
    end_bal = end_balance_cents / 100.0
    net_pnl = round(end_eq - 1000.0, 2)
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
        holds = [t['holding_min'] for t in trades]
        wins = [x for x in pnls if x > 0]
        losses = [-x for x in pnls if x < 0]
        wr = round(100.0 * len(wins) / nt, 2)
        gp = sum(wins)
        gl = sum(losses)
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)
        exp = round(sum(pnls) / nt, 2)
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
        wr = pf = exp = avg_h = med_h = 0.0
        max_cl = 0

    return {
        'initial_capital': 1000.0,
        'balance': round(end_bal, 2),
        'equity': round(end_eq, 2),
        'net_pnl': net_pnl,
        'ret_pct': ret_pct,
        'max_dd_pct': round(dd_pct, 2),
        'sharpe': round(sharpe, 2),
        'sharpe_reliable': bool(n_days >= 20),
        'sortino': round(sortino, 2),
        'calmar': round(calmar, 2),
        'trades': nt,
        'win_rate_pct': wr,
        'profit_factor': pf,
        'expectancy_usd': exp,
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
    latest_ts: int,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    mode = spec['mode']

    q_states = {s: int(indicators[s]['state'][-1]) for s in spec['q_seconds']}
    all_long = all(v == 1 for v in q_states.values())
    all_short = all(v == -1 for v in q_states.values())
    q_desc = ' / '.join(f"Q{s//60}={'BUY' if v==1 else ('SELL' if v==-1 else '无')}" for s, v in q_states.items())
    if mode == -1:
        q_pass, q_bias = all_short, ('SHORT' if all_short else 'NEUTRAL')
    elif mode == 1:
        q_pass, q_bias = all_long, ('LONG' if all_long else 'NEUTRAL')
    else:
        q_pass = all_long or all_short
        q_bias = 'LONG' if all_long else ('SHORT' if all_short else 'NEUTRAL')
    checks.append({'name': '多周期 Q-Trend 共振', 'category': '入场', 'passed': q_pass, 'bias': q_bias, 'detail': q_desc})

    ms = spec['macd_seconds']
    dif = float(indicators[ms]['dif'][-1])
    if mode == -1:
        m_pass, m_bias = dif < 0, ('SHORT' if dif < 0 else 'NEUTRAL')
    elif mode == 1:
        m_pass, m_bias = dif > 0, ('LONG' if dif > 0 else 'NEUTRAL')
    else:
        m_pass = (dif > 0 and q_bias == 'LONG') or (dif < 0 and q_bias == 'SHORT') or (q_bias == 'NEUTRAL' and dif != 0)
        m_bias = 'LONG' if dif > 0 else ('SHORT' if dif < 0 else 'NEUTRAL')
    checks.append({
        'name': f'M{ms//60} MACD DIF 方向',
        'category': '入场',
        'passed': m_pass,
        'bias': m_bias,
        'detail': f'当前 DIF = {dif:+.3f}（{"多头区" if dif > 0 else "空头区"}）',
    })

    reg = spec['regime']
    if reg == 'MOM240':
        rv = int(native[14400]['MOM'][-1])
        rb = 'LONG' if rv == 1 else ('SHORT' if rv == -1 else 'NEUTRAL')
        rp = (rv == -1) if mode == -1 else ((rv == 1) if mode == 1 else (rv != 0 and (q_bias == 'NEUTRAL' or rb == q_bias)))
        checks.append({'name': '4H 动量趋势门控', 'category': '过滤', 'passed': rp, 'bias': rb,
                       'detail': f'4H 动量方向：{"上涨(+1)" if rv == 1 else ("下跌(-1)" if rv == -1 else "震荡中性(0)")}'})
    elif reg == 'MAD':
        rv = int(native[86400]['MA'][-1])
        rb = 'LONG' if rv == 1 else ('SHORT' if rv == -1 else 'NEUTRAL')
        rp = (rv == -1) if mode == -1 else ((rv == 1) if mode == 1 else (rv != 0 and (q_bias == 'NEUTRAL' or rb == q_bias)))
        checks.append({'name': '日线均线趋势门控', 'category': '过滤', 'passed': rp, 'bias': rb,
                       'detail': f'日线 SMA5/SMA20：{"多头排列" if rv == 1 else ("空头排列" if rv == -1 else "交叉震荡")}'})

    htf_mode = spec['htf_mode']
    if htf_mode in (1, 2):
        hs = 1800 if htf_mode == 1 else 3600
        hv = int(indicators[hs]['state'][-1])
        hb = 'LONG' if hv == 1 else ('SHORT' if hv == -1 else 'NEUTRAL')
        hp = (hv == -1) if mode == -1 else ((hv == 1) if mode == 1 else (hv != 0 and (q_bias == 'NEUTRAL' or hb == q_bias)))
        checks.append({'name': f'Q{hs//60} 大周期共振', 'category': '过滤', 'passed': hp, 'bias': hb,
                       'detail': f'Q{hs//60} 当前状态：{"BUY" if hv == 1 else ("SELL" if hv == -1 else "无")}'})

    cm = spec['chop_mode']
    if cm == 5:
        atr5 = float(native[300]['atr'][-1])
        ok_atr = 2.0 <= atr5 <= 10.0
        checks.append({'name': '5m ATR14 波动区间过滤', 'category': '过滤', 'passed': ok_atr, 'bias': 'NEUTRAL',
                       'detail': f'当前 M5 ATR14 = {atr5:.2f} 美元/盎司（要求 2.00 ~ 10.00）'})
    elif cm == 3:
        er15 = float(native[900]['efficiency'][-1])
        ok_er = er15 >= 0.25
        checks.append({'name': '15m 效率比(ER)震荡过滤', 'category': '过滤', 'passed': ok_er, 'bias': 'NEUTRAL',
                       'detail': f'当前 M15 ER = {er15:.3f}（要求 ≥ 0.250）'})

    if spec['session_mode'] == 2:
        h_utc2 = ((latest_ts + 7200) // 3600) % 24
        ok_s = 6 <= h_utc2 < 21
        checks.append({'name': '活跃时段过滤 (06-21 UTC+2)', 'category': '过滤', 'passed': ok_s, 'bias': 'NEUTRAL',
                       'detail': f'当前 UTC+2 小时 = {h_utc2:02d}:00（{"允许交易" if ok_s else "休眠时段"}）'})

    cd = risk_state['cooldown_remaining_min']
    br = risk_state['daily_breaker_active']
    cl = risk_state['day_consec_losses']
    bl = risk_state['breaker_limit']
    checks.append({
        'name': '风控冷却与日内连亏熔断',
        'category': '风控',
        'passed': (not br) and (cd <= 0),
        'bias': 'NEUTRAL',
        'detail': f'今日连亏 {cl}/{bl if bl else "∞"} 笔；冷却剩余 {cd:.0f} 分钟（{"正常放行" if (not br and cd <= 0) else "暂停开仓"}）',
    })

    exs = spec['exit_seconds']
    ex_st = int(indicators[exs]['state'][-1])
    checks.append({
        'name': f'独立退出监控 (Q{exs//60})',
        'category': '退出',
        'passed': True,
        'bias': 'LONG' if ex_st == 1 else ('SHORT' if ex_st == -1 else 'NEUTRAL'),
        'detail': f'当前 Q{exs//60} = {"BUY" if ex_st == 1 else "SELL"}（新反向信号出现时强制平仓）',
    })
    return checks


def _resolve_window_start(period: str, window_days: int | None, min_ts: int, max_end: int) -> tuple[int, str, str]:
    if period in PERIOD_PRESETS:
        p = PERIOD_PRESETS[period]
        y, m, d = p['anchor_utc2']
        anchor = int(datetime(y, m, d, tzinfo=TZ2).timestamp())
        return max(min_ts + 300, anchor), period, p['label']
    days = window_days or 14
    # Align to UTC+2 00:00 midnight so start boundary does not drift every minute
    cur_day_start = ((max_end + 7200) // 86400) * 86400 - 7200
    anchor = cur_day_start - days * 86400
    return max(min_ts + 300, anchor), f'd{days}', f'近 {days} 天'


class XauusdLiveService:
    """Thread-safe, read-only live XAUUSD strategy & paper execution service."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._base_times: np.ndarray | None = None
        self._base_ohlc: np.ndarray | None = None
        self._mongo_uri: str | None = None
        self._tape_cache_ts: int = 0
        self._tape_cache_ind: tuple[np.ndarray, np.ndarray, str, dict[int, dict[str, np.ndarray]], dict[int, dict[str, np.ndarray]]] | None = None
        self._bundle_cache: dict[tuple[int, str], dict[str, Any]] = {}

    def _ensure_base_history(self) -> tuple[np.ndarray, np.ndarray]:
        if self._base_times is not None and self._base_ohlc is not None:
            return self._base_times, self._base_ohlc
        if HISTORY_TAPE_PATH.exists():
            with np.load(HISTORY_TAPE_PATH) as z:
                times = z['times']
                ohlc = z['ohlc']
            # Keep from 2026-05-01 (~220 days) so H2 2026 (07-01) has full 60-day warmup!
            cutoff = int(datetime(2026, 5, 1, tzinfo=TZ2).timestamp())
            mask = times >= cutoff
            self._base_times = times[mask].astype(np.int64)
            self._base_ohlc = ohlc[mask].astype(np.float64)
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
            indicators[s] = _calc_qtrend_and_macd(raw)
        native: dict[int, dict[str, np.ndarray]] = {
            s: _calc_regime_cols(indicators[s], s) for s in (300, 900, 3600, 14400)
        }
        daily_raw = _aggregate_bars(times, ohlc, 86400, offset_seconds=7200)
        native[86400] = _calc_regime_cols(daily_raw, 86400)

        res = (times, ohlc, src_label, indicators, native)
        with self._lock:
            self._tape_cache_ts = int(times[-1])
            self._tape_cache_ind = res
            # Prune old bundle caches when a new minute arrives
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

        w_htf = np.zeros((len(w_times), 3), dtype=np.int8)
        for col, s in enumerate((1800, 3600, 14400)):
            v = indicators[s]
            ix = np.maximum(0, np.searchsorted(v['end'], w_times, side='right') - 1)
            w_htf[:, col] = v['state'][ix]

        all_specs: dict[str, tuple[str, dict[str, Any]]] = {
            'H_BI_OPT': ('H_BI 双向4H动量', STRATEGY_META['H_BI_OPT']['spec']),
            'B_BI_OPT': ('B_BI 双向日均线', STRATEGY_META['B_BI_OPT']['spec']),
            'A_S_OPT': ('A_S 主线做空', STRATEGY_META['A_S_OPT']['spec']),
            'H_L_OPT': ('H_L 只做多(4H动量)', INTERNAL_SUB_SPECS['H_L_OPT']),
            'A_BI_OPT': ('A_BI 双向短线', INTERNAL_SUB_SPECS['A_BI_OPT']),
        }

        runs: dict[tuple[str, str], dict[str, Any]] = {}
        for sid, (sname, spec) in all_specs.items():
            events, gate = _build_strategy_events(indicators, native, spec, w_start, w_end)
            exec_idx = np.searchsorted(w_times, events[:, 0]) if len(events) else np.zeros(0, dtype=np.int64)
            for sz_key, rs in (('eq25', True), ('fixed05', False)):
                runs[(sid, sz_key)] = _run_paper_engine(
                    w_times, w_ohlc_c, w_feats, w_htf, events, exec_idx, gate, spec, rs, sub_code=sid, sub_name=sname
                )

        for sz_key in ('eq25', 'fixed05'):
            members = STRATEGY_META['PORT_ALL_4WAY']['members']
            comb_eq = np.zeros(len(w_times), dtype=np.float64)
            comb_bal = np.zeros(len(w_times), dtype=np.float64)
            comb_trades: list[dict[str, Any]] = []
            sub_positions: list[dict[str, Any]] = []
            for m_id, wgt in members:
                r = runs[(m_id, sz_key)]
                comb_eq += wgt * r['curve']
                comb_bal += wgt * r['balance_curve']
                for tr in r['trades']:
                    comb_trades.append({**tr, 'pnl_usd': round(tr['pnl_usd'] * wgt, 2), 'weight_pct': int(wgt * 100)})
                sub_positions.append({
                    'id': m_id,
                    'name': all_specs[m_id][0],
                    'weight_pct': int(wgt * 100),
                    'position': r['position'],
                    'risk_state': r['risk_state'],
                    'window_pnl_usd': r['metrics']['net_pnl'],
                    'window_trades': r['metrics']['trades'],
                    'window_win_rate': r['metrics']['win_rate_pct'],
                })
            comb_trades.sort(key=lambda x: x['exit_ts'])
            for idx_t, tr in enumerate(comb_trades, 1):
                tr['id'] = idx_t
            peaks = np.maximum.accumulate(np.concatenate(([float(INITIAL_BALANCE_CENTS)], comb_eq)))
            dd_p = float(np.max(1.0 - np.concatenate(([float(INITIAL_BALANCE_CENTS)], comb_eq)) / np.maximum(1.0, peaks)) * 100.0)
            p_metrics = _compute_metrics(w_times, comb_eq, int(round(comb_bal[-1])), comb_trades, dd_p)
            runs[('PORT_ALL_4WAY', sz_key)] = {
                'curve': np.rint(comb_eq).astype(np.int64),
                'balance_curve': np.rint(comb_bal).astype(np.int64),
                'trades': comb_trades,
                'position': None,
                'sub_positions': sub_positions,
                'metrics': p_metrics,
                'risk_state': {
                    'day_consec_losses': max(sp['risk_state']['day_consec_losses'] for sp in sub_positions),
                    'breaker_limit': None,
                    'daily_breaker_active': any(sp['risk_state']['daily_breaker_active'] for sp in sub_positions),
                    'cooldown_remaining_min': max(sp['risk_state']['cooldown_remaining_min'] for sp in sub_positions),
                    'planned_next_sl_usd': round(float(np.mean([sp['risk_state']['planned_next_sl_usd'] for sp in sub_positions])), 2),
                    'planned_next_lots': round(sum(sp['risk_state']['planned_next_lots'] * sp['weight_pct'] / 100.0 for sp in sub_positions), 2),
                },
            }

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
            {'name': '4H 动量 (MOM240)', 'state': _reg_label(int(native[14400]['MOM'][-1]))},
            {'name': '日线均线 (MAD)', 'state': _reg_label(int(native[86400]['MA'][-1]))},
            {'name': '1H 均线 (MA60)', 'state': _reg_label(int(native[3600]['MA'][-1]))},
            {'name': '4H Q趋势 (Q240)', 'state': _reg_label(int(indicators[14400]['state'][-1]))},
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

    def list_strategies(self, sizing: str = 'eq25', period: str = 'dec_live', window_days: int | None = None) -> dict[str, Any]:
        bundle = self._compute_bundle(period, window_days)
        items = []
        for sid, meta in STRATEGY_META.items():
            run = bundle['runs'][(sid, sizing)]
            pos = run['position']
            active_subs = sum(1 for sp in run.get('sub_positions', []) if sp['position'] is not None) if sid == 'PORT_ALL_4WAY' else (1 if pos else 0)
            items.append({
                'id': sid,
                'name': meta['name'],
                'short_name': meta['short_name'],
                'badge': meta['badge'],
                'mode': meta['mode'],
                'mode_label': meta['mode_label'],
                'summary': meta['summary'],
                'active_positions': active_subs,
                'current_side': pos['side'] if pos else ('PORTFOLIO' if active_subs > 0 else 'FLAT'),
                'window_metrics': run['metrics'],
                'benchmark_18m': meta['benchmark_18m'][sizing],
            })
        return {
            'meta': self._build_meta(bundle),
            'quote': bundle['quote'],
            'strategies': items,
        }

    def get_snapshot(
        self,
        strategy_id: str = 'H_BI_OPT',
        sizing: str = 'eq25',
        timeframe: str = '15m',
        bars: int = 1200,
        period: str = 'dec_live',
        window_days: int | None = None,
        focus_ts: int | None = None,
    ) -> dict[str, Any]:
        if strategy_id not in STRATEGY_META:
            raise KeyError(f'未知策略: {strategy_id}')
        if sizing not in ('eq25', 'fixed05'):
            raise ValueError('sizing 仅支持 eq25 或 fixed05')
        if timeframe not in TF_MAP:
            raise ValueError(f'timeframe 仅支持 {", ".join(TF_MAP.keys())}')

        bundle = self._compute_bundle(period, window_days)
        meta_cfg = STRATEGY_META[strategy_id]
        run = bundle['runs'][(strategy_id, sizing)]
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
            candles.append({
                'time': int(ind['start'][j]),
                'open': round(float(ind['open'][j]), 2),
                'high': round(float(ind['high'][j]), 2),
                'low': round(float(ind['low'][j]), 2),
                'close': round(float(ind['close'][j]), 2),
                'q_state': 'BUY' if st == 1 else ('SELL' if st == -1 else 'NONE'),
                'is_forming': False,
            })

        # Append live forming (in-progress) bar on >=5m charts when viewing the live tail!
        if end_idx == n_ind and tf_sec > 60 and n_ind > 0:
            last_end = int(ind['end'][-1])
            last_q = candles[-1]['q_state'] if candles else 'NONE'
            forming = _build_forming_bar(bundle['times'], bundle['ohlc'], tf_sec, last_end, last_q)
            if forming is not None:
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
                    'label': f"平{'多' if tr['side']=='LONG' else '空'} {tr['pnl_usd']:+.1f}$",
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
                    'pnl_usd': pos['floating_pnl_usd'],
                    'reason': '持仓中',
                    'sub_strategy': meta_cfg['short_name'],
                })
        markers.sort(key=lambda m: (m['time'], 0 if m['kind'] == 'ENTRY' else 1))

        w_times = bundle['w_times']
        curve = run['curve']
        bal_curve = run['balance_curve']
        step = max(1, len(w_times) // 400)
        eq_pts = [
            {'time': int(w_times[i]), 'equity': round(float(curve[i]) / 100.0, 2), 'balance': round(float(bal_curve[i]) / 100.0, 2)}
            for i in range(0, len(w_times), step)
        ]
        if len(w_times) and (not eq_pts or eq_pts[-1]['time'] != int(w_times[-1])):
            eq_pts.append({
                'time': int(w_times[-1]),
                'equity': round(float(curve[-1]) / 100.0, 2),
                'balance': round(float(bal_curve[-1]) / 100.0, 2),
            })

        if strategy_id == 'PORT_ALL_4WAY':
            cond_checks = []
            for sp in run['sub_positions']:
                p_obj = sp['position']
                cond_checks.append({
                    'name': f"{sp['name']} ({sp['weight_pct']}%)",
                    'category': '子仓',
                    'passed': p_obj is not None or (not sp['risk_state']['daily_breaker_active'] and sp['risk_state']['cooldown_remaining_min'] <= 0),
                    'bias': p_obj['side'] if p_obj else 'NEUTRAL',
                    'detail': (
                        f"持{'多' if p_obj['side']=='LONG' else '空'} {p_obj['lots']}手 @ {p_obj['entry_price']:.2f}，"
                        f"动态保护价 {p_obj['current_stop_price']:.2f}，浮盈 {p_obj['floating_pnl_usd']:+.2f}$"
                        if p_obj else
                        f"空仓监控中（区间累计 {sp['window_pnl_usd']:+.2f}$ / {sp['window_trades']}笔）"
                    ),
                })
            active_n = sum(1 for sp in run['sub_positions'] if sp['position'] is not None)
            status = 'PORTFOLIO_ACTIVE' if active_n > 0 else 'FLAT_READY'
            status_label = f'组合运行中（{active_n}/4 子策略持仓）' if active_n > 0 else '组合监控中（全部空仓等待信号）'
        else:
            cond_checks = _build_condition_checks(
                meta_cfg['spec'], bundle['indicators'], bundle['native'], run['risk_state'], bundle['latest_ts']
            )
            if pos is not None:
                status = 'HOLDING_LONG' if pos['side'] == 'LONG' else 'HOLDING_SHORT'
                status_label = f"模拟持{'多' if pos['side'] == 'LONG' else '空'} {pos['lots']} 手（{'追踪保护已激活' if pos['trail_active'] else '初始ATR止损保护中'}）"
            elif run['risk_state']['daily_breaker_active']:
                status = 'DAILY_CIRCUIT_BREAKER'
                status_label = '触发日内连亏熔断（今日暂停开仓）'
            elif run['risk_state']['cooldown_remaining_min'] > 0:
                status = 'COOLDOWN'
                status_label = f"止损后冷却中（剩余 {run['risk_state']['cooldown_remaining_min']:.0f} 分钟）"
            else:
                all_filters = all(c['passed'] for c in cond_checks if c['category'] in ('过滤', '风控'))
                status = 'FLAT_READY' if all_filters else 'FLAT_FILTERED'
                status_label = '空仓待机（过滤门控已通过，等待新入场共振）' if all_filters else '空仓观望（当前被震荡/大周期过滤拦截）'

        strategy_cards = []
        for sid, m in STRATEGY_META.items():
            sr = bundle['runs'][(sid, sizing)]
            sp_pos = sr['position']
            strategy_cards.append({
                'id': sid,
                'name': m['name'],
                'short_name': m['short_name'],
                'badge': m['badge'],
                'mode': m['mode'],
                'mode_label': m['mode_label'],
                'current_side': sp_pos['side'] if sp_pos else ('PORTFOLIO' if sid == 'PORT_ALL_4WAY' and any(x['position'] for x in sr['sub_positions']) else 'FLAT'),
                'window_pnl': sr['metrics']['net_pnl'],
                'window_dd': sr['metrics']['max_dd_pct'],
                'window_trades': sr['metrics']['trades'],
                'sharpe_18m': m['benchmark_18m'][sizing]['sharpe'],
            })

        return {
            'meta': self._build_meta(bundle),
            'quote': bundle['quote'],
            'strategy': {
                'id': strategy_id,
                'name': meta_cfg['name'],
                'short_name': meta_cfg['short_name'],
                'badge': meta_cfg['badge'],
                'mode': meta_cfg['mode'],
                'mode_label': meta_cfg['mode_label'],
                'sizing': sizing,
                'sizing_label': '等风险 ≤$25/笔 (动态手数)' if sizing == 'eq25' else '固定 0.05 手 (5盎司)',
                'summary': meta_cfg['summary'],
                'rules': meta_cfg['rules'],
                'benchmark_18m': meta_cfg['benchmark_18m'][sizing],
            },
            'strategy_cards': strategy_cards,
            'signal_matrix': bundle['signal_matrix'],
            'regime_states': bundle['regime_states'],
            'condition_checks': cond_checks,
            'live_execution': {
                'status': status,
                'status_label': status_label,
                'position': pos,
                'sub_positions': run.get('sub_positions', []),
                'risk_state': run['risk_state'],
            },
            'metrics': run['metrics'],
            'timeframe': timeframe,
            'candles': candles,
            'markers': markers,
            'equity_curve': eq_pts,
            'trades': list(reversed(run['trades'][-250:])),
        }

    def _build_meta(self, bundle: dict[str, Any]) -> dict[str, Any]:
        latest_end = bundle['latest_ts'] + 60
        age_sec = max(0, int(time.time()) - latest_end)
        window_days = max(1, round((bundle['w_end'] - bundle['w_start']) / 86400))
        return {
            'symbol': 'XAUUSD',
            'updated_at_epoch': latest_end,
            'updated_at_utc2': _fmt_ts(latest_end, TZ2),
            'updated_at_bj': _fmt_ts(latest_end, BJ),
            'latest_bar_age_seconds': age_sec,
            'is_live_fresh': age_sec <= 300,
            'data_source': bundle['src_label'],
            'spread_usd': 0.50,
            'period': bundle['period_key'],
            'period_label': bundle['period_label'],
            'window_days': window_days,
            'window_start_utc2': _fmt_ts(bundle['w_start'], TZ2),
            'window_start_bj': _fmt_ts(bundle['w_start'], BJ),
            'compute_ms': bundle['compute_ms'],
            'execution_mode': 'PAPER_SIMULATION',
        }
