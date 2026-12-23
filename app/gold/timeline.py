"""Read-only EC02 timeline. The recorded simulator always starts with its own capital."""

from datetime import datetime

import numpy as np

from app.gold.daily import summarize
from app.services import xauusd_live_service as base

PERIOD = "ec02_timeline"
NATIVE = "ec02_native"
PAPER = "dec_live"


def _day(ts):
    return datetime.fromtimestamp(int(ts), base.BJ).date().isoformat()


def native_segment(minutes, run, qty):
    """Exclude the entire unfinished trade, including its earlier daily marks.

    Retain its entry separately so no exit is fabricated at the first live decision.
    At a same-minute reversal the preceding trade's realized P&L remains in balance.
    """
    cutoff = run["position"]
    curve = run["curve"].copy()
    balance = run["balance_curve"]
    if cutoff:
        i = np.searchsorted(minutes, cutoff["entry_ts"])
        curve[i:] = balance[i:]
    points = (curve - base.INITIAL_BALANCE_CENTS) // qty
    closed = dict(run, curve=curve, points_curve=points, position=None)
    daily = summarize(minutes, closed, qty)
    return dict(
        minutes=minutes,
        curve=curve,
        balance_curve=balance,
        points_curve=points,
        daily={d["date"]: d["net_points"] for d in daily},
        trades=[dict(t, origin=NATIVE) for t in run["trades"]],
        cutoff_position=dict(cutoff, origin=NATIVE) if cutoff else None,
        skips=run["metrics"]["margin_skips"],
        first_skip=run["metrics"]["first_margin_skip_bj"],
    )


def join(bundle, segment):
    """Join [native start, first decision) with [first decision, now).

    Do not rerun the live engine with a historical equity or position. Only
    translate the *display* series by the previously closed result.
    """
    key = (bundle.get("strategy_id", base.PRIMARY_STRATEGY_ID), "lot001")
    paper = bundle["runs"][key]
    times = bundle["w_times"]
    start = bundle["ledger"][0]
    if start is not None and times[0] < start:
        raise ValueError("实时模拟包含首次判断前的记录")
    rows = segment["trades"] if segment else []
    cutoff = segment["cutoff_position"] if segment else None
    native_cents = int(segment["points_curve"][-1]) if segment else 0
    offset = native_cents * base.SIZING_SPECS[key[1]]["qty_oz"]
    trades = rows + [
        dict(t, origin=PAPER, id=i)
        for i, t in enumerate(paper["trades"], len(rows) + 1)
    ]
    run = dict(paper, trades=trades, cutoff_position=cutoff)
    if paper["position"]:
        run["position"] = dict(paper["position"], origin=PAPER)
    if segment:
        before = segment["minutes"]
        if before[-1] >= (start if start is not None else bundle["w_end"]):
            raise ValueError("原生验证与实时模拟时间重叠")
        for col in ("curve", "balance_curve", "points_curve"):
            if start is None:
                run[col] = segment[col]
            else:
                delta = native_cents if col == "points_curve" else offset
                run[col] = np.concatenate((segment[col], paper[col] + delta))
        times = before if start is None else np.concatenate((before, times))
    curve = run["curve"]
    points = run["points_curve"]
    peaks = np.maximum.accumulate(np.maximum(curve, base.INITIAL_BALANCE_CENTS))
    dd_pct = float(np.max((peaks - curve) / peaks) * 100)
    dd_pts = float(np.max(np.maximum.accumulate(np.maximum(points, 0)) - points) / 100)
    metrics = base._compute_metrics(
        times,
        curve,
        int(run["balance_curve"][-1]),
        int(points[-1]),
        dd_pts,
        trades,
        dd_pct,
        day_offset=8 * 3600,
    )
    metrics["margin_skips"] = paper["metrics"]["margin_skips"] + (
        segment["skips"] if segment else 0
    )
    metrics["first_margin_skip_bj"] = (segment and segment["first_skip"]) or paper[
        "metrics"
    ]["first_margin_skip_bj"]
    run["metrics"] = metrics
    totals = dict(
        native_points=native_cents / 100,
        native_closed=len(rows),
        paper_points=paper["metrics"]["net_points"],
        paper_equity=paper["metrics"]["equity"],
        paper_closed=len(paper["trades"]),
        cutoff_count=int(cutoff is not None),
        native_cost_points=base.REPLAY_COST_CENTS / 100,
        native_end_exclusive=start if start is not None else bundle["w_end"],
    )
    return dict(
        bundle,
        period_key=PERIOD,
        period_label="EC02 原生验证与实时模拟",
        w_start=int(times[0]),
        w_times=times,
        runs={key: run},
        timeline=totals,
        native_days=segment["daily"] if segment else {},
    )


def tag_days(bundle, run, days):
    """Split the change of equity on a Beijing calendar day, including cutover."""
    native = bundle["native_days"]
    start = bundle["ledger"][0]
    first_paper = _day(start) if start is not None else None
    excluded = run["cutoff_position"]
    entry_day = _day(excluded["entry_ts"]) if excluded else None
    for row in days:
        date = row["date"]
        has_live = first_paper is not None and date >= first_paper
        row["origin"] = ("both" if date in native else PAPER) if has_live else NATIVE
        row["native_points"] = native.get(date, 0.0)
        row["paper_points"] = round(row["net_points"] - row["native_points"], 2)
        row["cutoff_count"] = int(date == entry_day)
        row["opened"] += row["cutoff_count"]
        if excluded and date >= entry_day and not has_live:
            row["ending_side"] = excluded["side"]
    return days


def sync_quote(result):
    """Keep split totals in sync with the newest quote used by the renderer."""
    totals = result["meta"]["timeline"]
    metrics = result["metrics"]
    totals["paper_points"] = round(metrics["net_points"] - totals["native_points"], 2)
    totals["paper_equity"] = round(
        metrics["equity"]
        - totals["native_points"] * base.SIZING_SPECS["lot001"]["usd_per_point"],
        2,
    )
    if result.get("equity_curve"):
        result["equity_curve"][-1].update(
            equity=metrics["equity"], points=metrics["net_points"]
        )
