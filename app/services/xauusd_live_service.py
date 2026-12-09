"""Read-only live XAUUSD multi-timeframe signal & pure-gold-points paper-execution service.

- All stop-loss, trailing activation, and dynamic trailing pullback distances are 100% pure XAUUSD
  price points (1 point = $1.00/oz quote move, e.g. 3500 -> 3495 = 5.00 points), completely
  independent of account balance or lot size.
- Opening lot size (0.01 / 0.05 / 0.10 lots = 1 / 5 / 10 oz) solely scales dollar PnL ($1 / $5 / $10 per point).
- Completed bars only for causal Q-Trend / MACD / ATR / Regime calculation (zero intrabar repaint).
- Appends real-time forming candle (aggregated from latest 1m bars) to 5m/15m/30m/1h/4h chart data so the rightmost bar moves live with current price.
- Fixed calendar-anchored paper windows (2026-12-01 live start, 2026-11-01, 2026-10-01, 2026-07-01) and focus_ts windowing for click-to-locate trade spotlight.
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

SIZING_SPECS: dict[str, dict[str, Any]] = {
    'lot001': {'qty_oz': 1, 'lots': 0.01, 'usd_per_point': 1.0, 'label': '固定 0.01 手 (1盎司 · 1点=$1)'},
    'lot005': {'qty_oz': 5, 'lots': 0.05, 'usd_per_point': 5.0, 'label': '固定 0.05 手 (5盎司 · 1点=$5)'},
    'lot010': {'qty_oz': 10, 'lots': 0.10, 'usd_per_point': 10.0, 'label': '固定 0.10 手 (10盎司 · 1点=$10)'},
}
LEGACY_SIZING_ALIASES: dict[str, str] = {
    'fixed05': 'lot005',
    'eq25': 'lot005',
}
LEGACY_STRATEGY_ALIASES: dict[str, str] = {
    'H_BI_OPT': 'H_BI_ATR',
    'A_S_OPT': 'A_BI_Q60_ATR',
    'B_BI_OPT': 'H_BI_UNI',
    'PORT_ALL_4WAY': 'PORT_HA_DUAL',
}

HALF_SPREAD_CENTS = 25  # 0.50 gold points total spread (Bid = Mid - 0.25, Ask = Mid + 0.25)
INITIAL_BALANCE_CENTS = 100000  # $1,000.00

HISTORY_TAPE_PATH = Path('/home/txy/Documents/Codex/2026-12-03/stock-xauusd/work/xau-long-study/tape-1m-202506-20261208.npz')
READER_ENV_PATH = Path.home() / '.config/xauusd/reader.env'

# Finalized pure-gold-points strategies empirically selected from 52,910 + 6,565 backtests (zero hidden switches)
STRATEGY_META: dict[str, dict[str, Any]] = {
    'H_BI_ATR': {
        'id': 'H_BI_ATR',
        'name': 'H双向+4H动量 · 纯5mATR动态点数版',
        'short_name': 'H双向 · 4H动量 (5mATR)',
        'badge': '稳健低回撤首选',
        'mode': 'BI',
        'mode_label': '多空双向',
        'summary': '504组3×5mATR+ATR回撤参数中98.8%全盈利，叠加“满12点缩损至-5点”中段减损台阶后，18个月净赚 +2,315.6 点，0.05手最大回撤压低至 25.0%，点数夏普 2.93。',
        'rules': [
            '入场信号（零附加杂项开关）：Q1 + Q5 + Q15 + Q240 四周期方向一致，且 4H MACD DIF 同向 + 4H 动量(MOM240)同向',
            '纯点数动态初始止损：开仓即设 3.0 × 5mATR14 黄金点数，并限制在 [6.00, 18.00] 点区间（与账户资金无关）',
            '中段减损台阶：持仓最高浮盈达到 12.00 点时，将止损上移缩减至 -5.00 点（砍半初始风险，同时保留波段呼吸空间）',
            '纯点数动态回撤止盈：最高浮盈达到 18.00 点后激活追踪，从最高浮盈回撤 2.0 × 5mATR14 点数时锁盈平仓（不封顶）；Q60 新反向信号退出',
        ],
        'base_18m': {
            'net_points': 2315.6,
            'max_dd_pct_005': 25.0,
            'sharpe': 2.93,
            'sortino': 5.68,
            'win_rate': 42.1,
            'avg_hold_min': 224.0,
            'win_months': '15/19',
        },
        'spec': {
            'mode': 0,
            'q_seconds': (60, 300, 900, 14400),
            'macd_seconds': 14400,
            'exit_seconds': 3600,
            'regime': 'MOM240',
            # Pure gold-points SL, mid-stage risk-cut step & ATR trailing TP (cents = 0.01 point):
            'sl_atr_mult': 3.0,
            'sl_min_c': 600,
            'sl_max_c': 1800,
            'mid_act_c': 1200,
            'mid_lock_c': -500,
            'act_points_c': 1800,
            'trail_atr_mult': 2.0,
            'trail_atr_tf': 0,  # 0 = 5mATR, 1 = 15mATR
        },
    },
    'A_BI_Q60_ATR': {
        'id': 'A_BI_Q60_ATR',
        'name': 'A双向+1H顺势 · 15mATR普适点数版',
        'short_name': 'A双向 · 1H顺势 (高收益)',
        'badge': '总点数进攻王',
        'mode': 'BI',
        'mode_label': '多空双向',
        'summary': '原Q1+Q5+Q15/M1主线叠加1H_Q顺势、3×5mATR(6~22点)止损与“满15点锁+3点保本”台阶，18个月净赚 +3,389.7 点（0.05手+$16,949），点数夏普 2.83，双倍点差仍赚 +2,316.1 点。',
        'rules': [
            '入场信号（零附加杂项开关）：Q1 + Q5 + Q15 三周期方向一致，且 1m MACD DIF 同向 + 1H Q-Trend(Q60) 同向顺势',
            '纯点数动态初始止损：开仓即设 3.0 × 5mATR14 黄金点数，限制在 [6.00, 22.00] 点区间（高波动抗毛刺，不增回撤）',
            '中段保本锁盈台阶：持仓最高浮盈达到 15.00 点时，将保护止损抬升至 +3.00 点（防止高浮盈单反手打成满额止损）',
            '纯点数动态回撤止盈：最高浮盈达到 20.00 点后激活追踪，从最高浮盈回撤 1.5 × 15mATR14 点数时锁盈平仓（不封顶）；Q30 新反向信号退出',
        ],
        'base_18m': {
            'net_points': 3389.7,
            'max_dd_pct_005': 48.3,
            'sharpe': 2.83,
            'sortino': 5.52,
            'win_rate': 47.6,
            'avg_hold_min': 207.4,
            'win_months': '15/19',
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
    'H_BI_UNI': {
        'id': 'H_BI_UNI',
        'name': 'H双向+4H动量 · 15mATR全场普适版',
        'short_name': 'H双向 · 15mATR普适版',
        'badge': '零定制普适#1',
        'mode': 'BI',
        'mode_label': '多空双向',
        'summary': '使用跨8套双向策略盲选第一的普适参数（满20点按1.5×15mATR追踪）叠加“满12点缩损至-5点”，18个月净赚 +2,214.0 点，最大回撤降到 30.8%，点数夏普 2.75。',
        'rules': [
            '入场信号（零附加杂项开关）：Q1 + Q5 + Q15 + Q240 四周期方向一致，且 4H MACD DIF 同向 + 4H 动量(MOM240)同向',
            '纯点数动态初始止损：开仓即设 3.0 × 5mATR14 黄金点数，限制在 [6.00, 18.00] 点区间',
            '中段减损台阶：最高浮盈达到 12.00 点时，将止损缩减至 -5.00 点',
            '纯点数动态回撤止盈：最高浮盈满 20.00 点后按 1.5 × 15mATR14 点数回撤追踪（不封顶）；Q60 新反向信号退出',
        ],
        'base_18m': {
            'net_points': 2214.0,
            'max_dd_pct_005': 30.8,
            'sharpe': 2.75,
            'sortino': 5.38,
            'win_rate': 38.1,
            'avg_hold_min': 260.0,
            'win_months': '15/19',
        },
        'spec': {
            'mode': 0,
            'q_seconds': (60, 300, 900, 14400),
            'macd_seconds': 14400,
            'exit_seconds': 3600,
            'regime': 'MOM240',
            'sl_atr_mult': 3.0,
            'sl_min_c': 600,
            'sl_max_c': 1800,
            'mid_act_c': 1200,
            'mid_lock_c': -500,
            'act_points_c': 2000,
            'trail_atr_mult': 1.5,
            'trail_atr_tf': 1,  # 1 = 15mATR
        },
    },
    'PORT_HA_DUAL': {
        'id': 'PORT_HA_DUAL',
        'name': 'H+A 双主力纯点数等权组合',
        'short_name': 'H+A 双主力等权组合',
        'badge': '攻守兼备组合',
        'mode': 'PORT',
        'mode_label': '双主力组合',
        'summary': '50% H双向(满12点缩损-5点+5mATR追踪) + 50% A双向(6~22点止损+满15点锁+3点+15mATR追踪) 独立子仓运行，18个月组合净点数 +2,852.7 点，组合夏普 3.14。',
        'rules': [
            '组合架构：2 套跨牛熊抗双倍点差主力策略各占 50% 权重，各自独立按纯黄金点数执行开平仓、中段台阶与 ATR 追踪',
            '子策略 1 (50%)：H双向 · 4H动量（3.0×5mATR[6~18点] 止损 | 满12点缩损-5点 | 满18点按 2.0×5mATR 点数回撤追踪 + Q60退出）',
            '子策略 2 (50%)：A双向 · 1H顺势（3.0×5mATR[6~22点] 止损 | 满15点锁+3点保本 | 满20点按 1.5×15mATR 点数回撤追踪 + Q30退出）',
        ],
        'base_18m': {
            'net_points': 2852.7,
            'max_dd_pct_005': 23.8,
            'sharpe': 3.14,
            'sortino': 6.25,
            'win_rate': 45.9,
            'avg_hold_min': 210.0,
            'win_months': '16/19',
        },
        'members': [
            ('H_BI_ATR', 0.50),
            ('A_BI_Q60_ATR', 0.50),
        ],
    },
}

REASON_LABELS = {
    0: '初始ATR点数止损(跳空首价)',
    2: '退出周期Q反向信号',
    4: '初始ATR点数止损(触价)',
    6: 'ATR动态点数回撤止盈(首价)',
    7: 'ATR动态点数回撤止盈(触价)',
    8: '中段减损/保本台阶(首价)',
    9: '中段减损/保本台阶(触价)',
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
    scale = usd_per_pt / 5.0
    net_pts = float(base_18m['net_points'])
    # Scale drawdown estimate monotonically around 0.05-lot empirical DD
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
        'scale_factor': scale,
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
        reg_map = {
            'MOM240': (14400, 'MOM'),
            'MAD': (86400, 'MA'),
            'MA60': (3600, 'MA'),
            'Q60': (3600, 'Q'),
            'Q240': (14400, 'Q'),
        }
        rs, rcol = reg_map[regime]
        rv = native[rs]
        rix = np.maximum(0, np.searchsorted(rv['end'], events[:, 0], side='right') - 1)
        gate = (rv[rcol][rix] == events[:, 1])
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
) -> dict[str, Any]:
    """Strictly causal 1-minute pure-gold-points execution engine (matches run_xau_atr3_f5_study.py 1-to-1)."""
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
            # Legacy compatibility fields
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

        # 3. Intrabar protective check & causal end-of-minute mid-step + ATR points trailing update
        if side != 0:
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

        # 4. Mark-to-market account equity & pure cumulative gold points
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
            # Legacy compatibility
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
            'trail_rule_short': f'满{act_pts:g}点回撤{trail_mult:g}×{trail_tf_lbl}({planned_trail_pts:.2f}点)',
            # Legacy compatibility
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
        checks.append({
            'name': '4H 动量顺势门控 (MOM240)',
            'category': '顺势',
            'passed': rp,
            'bias': rb,
            'detail': f'4H 动量方向：{"多头趋势(+1)" if rv == 1 else ("空头趋势(-1)" if rv == -1 else "盘整观望(0)")}',
        })
    elif reg == 'Q60':
        rv = int(indicators[3600]['state'][-1])
        rb = 'LONG' if rv == 1 else ('SHORT' if rv == -1 else 'NEUTRAL')
        rp = (rv == -1) if mode == -1 else ((rv == 1) if mode == 1 else (rv != 0 and (q_bias == 'NEUTRAL' or rb == q_bias)))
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
    tr_tf_s = '5mATR' if spec['trail_atr_tf'] == 0 else '15mATR'
    sl_min_pts = spec['sl_min_c'] / 100.0
    sl_max_pts = spec['sl_max_c'] / 100.0
    checks.append({
        'name': '3.0×5mATR 动态点数初始止损',
        'category': '止损',
        'passed': True,
        'bias': 'NEUTRAL',
        'detail': f'当前 5mATR = {atr5:.2f} 点 → 下笔初始止损 = {sl_pts:.2f} 点（限 {sl_min_pts:.2f} ~ {sl_max_pts:.2f} 点）',
    })
    mid_act_pts = spec.get('mid_act_c', 0) / 100.0
    mid_lock_pts = spec.get('mid_lock_c', 0) / 100.0
    mid_desc = (
        f'先于满 {mid_act_pts:g} 点{"锁 +" + f"{mid_lock_pts:g}" + " 点保本" if mid_lock_pts > 0 else "缩损至 " + f"{mid_lock_pts:g}" + " 点"}；'
        if mid_act_pts > 0 else ''
    )
    checks.append({
        'name': f'中段台阶 + ATR 动态点数回撤止盈 ({tr_tf_s})',
        'category': '止盈',
        'passed': True,
        'bias': 'NEUTRAL',
        'detail': f'{mid_desc}满 {act_pts:g} 点后启动追踪，当前 {spec["trail_atr_mult"]:g}×{tr_tf_s} 回撤距离 = {tr_pts:.2f} 点（15mATR={atr15:.2f} 点，不封顶）',
    })

    exs = spec['exit_seconds']
    ex_st = int(indicators[exs]['state'][-1])
    checks.append({
        'name': f'反向信号退出监控 (Q{exs//60})',
        'category': '退出',
        'passed': True,
        'bias': 'LONG' if ex_st == 1 else ('SHORT' if ex_st == -1 else 'NEUTRAL'),
        'detail': f'当前 Q{exs//60} = {"BUY" if ex_st == 1 else "SELL"}（出现新反向信号时平仓）',
    })
    return checks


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
    """Thread-safe, read-only live XAUUSD pure-points strategy & paper execution service."""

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

        single_ids = ('H_BI_ATR', 'A_BI_Q60_ATR', 'H_BI_UNI')
        runs: dict[tuple[str, str], dict[str, Any]] = {}
        for sid in single_ids:
            sname = STRATEGY_META[sid]['short_name']
            spec = STRATEGY_META[sid]['spec']
            events, gate = _build_strategy_events(indicators, native, spec, w_start, w_end)
            exec_idx = np.searchsorted(w_times, events[:, 0]) if len(events) else np.zeros(0, dtype=np.int64)
            for sz_key, sz_cfg in SIZING_SPECS.items():
                runs[(sid, sz_key)] = _run_pure_points_paper_engine(
                    w_times, w_ohlc_c, w_feats, events, exec_idx, gate, spec,
                    qty_oz=int(sz_cfg['qty_oz']), sub_code=sid, sub_name=sname,
                )

        # Dual portfolio combination: 50% H_BI_ATR + 50% A_BI_Q60_ATR
        for sz_key in SIZING_SPECS:
            members = STRATEGY_META['PORT_HA_DUAL']['members']
            comb_eq = np.zeros(len(w_times), dtype=np.float64)
            comb_bal = np.zeros(len(w_times), dtype=np.float64)
            comb_pts = np.zeros(len(w_times), dtype=np.float64)
            comb_trades: list[dict[str, Any]] = []
            sub_positions: list[dict[str, Any]] = []
            for m_id, wgt in members:
                r = runs[(m_id, sz_key)]
                comb_eq += wgt * r['curve']
                comb_bal += wgt * r['balance_curve']
                comb_pts += wgt * r['points_curve']
                for tr in r['trades']:
                    comb_trades.append({
                        **tr,
                        'points': round(tr['points'] * wgt, 2),
                        'pnl_usd': round(tr['pnl_usd'] * wgt, 2),
                        'weight_pct': int(wgt * 100),
                    })
                sub_positions.append({
                    'id': m_id,
                    'name': STRATEGY_META[m_id]['short_name'],
                    'weight_pct': int(wgt * 100),
                    'position': r['position'],
                    'risk_state': r['risk_state'],
                    'window_points': r['metrics']['net_points'],
                    'window_pnl_usd': r['metrics']['net_pnl'],
                    'window_trades': r['metrics']['trades'],
                    'window_win_rate': r['metrics']['win_rate_pct'],
                })
            comb_trades.sort(key=lambda x: x['exit_ts'])
            for idx_t, tr in enumerate(comb_trades, 1):
                tr['id'] = idx_t
            peaks_eq = np.maximum.accumulate(np.concatenate(([float(INITIAL_BALANCE_CENTS)], comb_eq)))
            dd_p = float(np.max(1.0 - np.concatenate(([float(INITIAL_BALANCE_CENTS)], comb_eq)) / np.maximum(1.0, peaks_eq)) * 100.0)
            pts_full = np.concatenate(([0.0], comb_pts))
            dd_pts = float(np.max(np.maximum.accumulate(pts_full) - pts_full)) / 100.0
            p_metrics = _compute_metrics(
                w_times, comb_eq, int(round(comb_bal[-1])), float(comb_pts[-1]), dd_pts, comb_trades, dd_p
            )
            sl_pts_avg = round(float(np.mean([sp['risk_state']['planned_next_sl_points'] for sp in sub_positions])), 2)
            tr_pts_avg = round(float(np.mean([sp['risk_state']['current_trail_pullback_points'] for sp in sub_positions])), 2)
            runs[('PORT_HA_DUAL', sz_key)] = {
                'curve': np.rint(comb_eq).astype(np.int64),
                'balance_curve': np.rint(comb_bal).astype(np.int64),
                'points_curve': np.rint(comb_pts).astype(np.int64),
                'trades': comb_trades,
                'position': None,
                'sub_positions': sub_positions,
                'metrics': p_metrics,
                'risk_state': {
                    'planned_next_sl_points': sl_pts_avg,
                    'planned_next_lots': round(sum(sp['risk_state']['planned_next_lots'] * sp['weight_pct'] / 100.0 for sp in sub_positions), 2),
                    'trail_activation_points': 19.0,
                    'current_trail_pullback_points': tr_pts_avg,
                    'trail_rule_short': f'H(满18点/2×5mATR) + A(满20点/1.5×15mATR)',
                    'day_consec_losses': 0,
                    'breaker_limit': None,
                    'daily_breaker_active': False,
                    'cooldown_remaining_min': 0.0,
                    'planned_next_sl_usd': sl_pts_avg,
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
            {'name': '4H 动量 (MOM240)', 'state': _reg_label(int(native[14400]['MOM'][-1]))},
            {'name': '1H Q趋势 (Q60)', 'state': _reg_label(int(indicators[3600]['state'][-1]))},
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
        items = []
        for sid, meta in STRATEGY_META.items():
            run = bundle['runs'][(sid, sz_key)]
            pos = run['position']
            active_subs = sum(1 for sp in run.get('sub_positions', []) if sp['position'] is not None) if sid == 'PORT_HA_DUAL' else (1 if pos else 0)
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
                'benchmark_18m': _benchmark_for_sizing(meta['base_18m'], sz_key),
            })
        return {
            'meta': self._build_meta(bundle),
            'quote': bundle['quote'],
            'strategies': items,
        }

    def get_snapshot(
        self,
        strategy_id: str = 'H_BI_ATR',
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
            candles.append({
                'time': int(ind['start'][j]),
                'open': round(float(ind['open'][j]), 2),
                'high': round(float(ind['high'][j]), 2),
                'low': round(float(ind['low'][j]), 2),
                'close': round(float(ind['close'][j]), 2),
                'q_state': 'BUY' if st == 1 else ('SELL' if st == -1 else 'NONE'),
                'is_forming': False,
            })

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

        if sid_norm == 'PORT_HA_DUAL':
            cond_checks = []
            for sp in run['sub_positions']:
                p_obj = sp['position']
                cond_checks.append({
                    'name': f"{sp['name']} ({sp['weight_pct']}%)",
                    'category': '子仓',
                    'passed': True,
                    'bias': p_obj['side'] if p_obj else 'NEUTRAL',
                    'detail': (
                        f"持{'多' if p_obj['side']=='LONG' else '空'} {p_obj['lots']}手 @ {p_obj['entry_price']:.2f}，"
                        f"保护线 {p_obj['current_stop_price']:.2f}，浮盈 {p_obj['floating_points']:+.2f}点 (${p_obj['floating_pnl_usd']:+.2f})"
                        if p_obj else
                        f"空仓待机（区间净赚 {sp['window_points']:+.2f} 点 / ${sp['window_pnl_usd']:+.2f} · {sp['window_trades']}笔）"
                    ),
                })
            active_n = sum(1 for sp in run['sub_positions'] if sp['position'] is not None)
            status = 'PORTFOLIO_ACTIVE' if active_n > 0 else 'FLAT_READY'
            status_label = f'双主力运行中（{active_n}/2 子策略持仓）' if active_n > 0 else '双主力监控中（空仓等待共振信号）'
        else:
            cond_checks = _build_condition_checks(
                meta_cfg['spec'], bundle['indicators'], bundle['native'], run['risk_state']
            )
            if pos is not None:
                status = 'HOLDING_LONG' if pos['side'] == 'LONG' else 'HOLDING_SHORT'
                status_label = f"模拟持{'多' if pos['side'] == 'LONG' else '空'} {pos['lots']} 手（{'ATR动态回撤追踪已激活' if pos['trail_active'] else '初始 3×5mATR 点数止损保护中'}）"
            else:
                trend_ok = all(c['passed'] for c in cond_checks if c['category'] == '顺势')
                status = 'FLAT_READY' if trend_ok else 'FLAT_FILTERED'
                status_label = '空仓待机（大周期顺势已就绪，等待 Q+MACD 新共振入场）' if trend_ok else '空仓观望（当前大周期处于盘整或反向，拦截逆势单）'

        strategy_cards = []
        for sid, m in STRATEGY_META.items():
            sr = bundle['runs'][(sid, sz_key)]
            sp_pos = sr['position']
            bm = _benchmark_for_sizing(m['base_18m'], sz_key)
            strategy_cards.append({
                'id': sid,
                'name': m['name'],
                'short_name': m['short_name'],
                'badge': m['badge'],
                'mode': m['mode'],
                'mode_label': m['mode_label'],
                'current_side': sp_pos['side'] if sp_pos else ('PORTFOLIO' if sid == 'PORT_HA_DUAL' and any(x['position'] for x in sr['sub_positions']) else 'FLAT'),
                'window_points': sr['metrics']['net_points'],
                'window_pnl': sr['metrics']['net_pnl'],
                'window_dd': sr['metrics']['max_dd_pct'],
                'window_trades': sr['metrics']['trades'],
                'sharpe_18m': bm['sharpe'],
                'points_18m': bm['net_points'],
            })

        return {
            'meta': self._build_meta(bundle),
            'quote': bundle['quote'],
            'strategy': {
                'id': sid_norm,
                'name': meta_cfg['name'],
                'short_name': meta_cfg['short_name'],
                'badge': meta_cfg['badge'],
                'mode': meta_cfg['mode'],
                'mode_label': meta_cfg['mode_label'],
                'sizing': sz_key,
                'sizing_label': SIZING_SPECS[sz_key]['label'],
                'usd_per_point': SIZING_SPECS[sz_key]['usd_per_point'],
                'summary': meta_cfg['summary'],
                'rules': meta_cfg['rules'],
                'benchmark_18m': _benchmark_for_sizing(meta_cfg['base_18m'], sz_key),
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
            'spread_points': 0.50,
            'spread_usd': 0.50,
            'period': bundle['period_key'],
            'period_label': bundle['period_label'],
            'window_days': window_days,
            'window_start_utc2': _fmt_ts(bundle['w_start'], TZ2),
            'window_start_bj': _fmt_ts(bundle['w_start'], BJ),
            'compute_ms': bundle['compute_ms'],
            'execution_mode': 'PAPER_SIMULATION',
        }
