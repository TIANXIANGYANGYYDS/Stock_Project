"""Beijing calendar-day results for the single-position gold paper engine."""

from datetime import date, timedelta
from typing import Any

import numpy as np

_DAY = 86400
_BJ = 8 * 3600
_EPOCH = date(1970, 1, 1)


def summarize(
    minutes: np.ndarray,
    run: dict[str, Any],
    qty_oz: int = 1,
    *,
    as_of: int | None = None,
) -> list[dict[str, Any]]:
    """Use full M1 marks and chronological fills, newest day first.

    Pass the engine's own UTC minute starts, including the open minute for live
    runs. An optional UTC timestamp includes its minute and carries the last mark
    through any gaps. For a fresh tick, pass the updated position in a shallow
    copy of the run so that only the final day's closing mark changes.
    """
    if not len(minutes) and as_of is None:
        return []
    if qty_oz <= 0:
        raise ValueError("qty_oz must be positive")

    until = int(as_of if as_of is not None else minutes[-1])
    start = min(int(minutes[0]), until) if len(minutes) else until
    first_day = (start + _BJ) // _DAY
    last_day = (until + _BJ) // _DAY
    # Search all exclusive day ends together. During a gap consecutive days
    # point to the same M1 mark, including any carried, unrealized P&L.
    stops = np.arange(first_day + 1, last_day + 2, dtype=np.int64) * _DAY - _BJ
    stops[-1] = (until // 60 + 1) * 60
    indices = np.searchsorted(minutes, stops) - 1

    trades = run["trades"]
    position = run["position"]
    cursor = 0
    holding = False
    # A position may already have opened and closed within the first minute.
    if len(minutes):
        initial = int(run["curve"][0]) - int(run["points_curve"][0]) * qty_oz
    else:
        initial = round(run["metrics"]["initial_capital"] * 100)
    balance = equity = initial
    rows = []
    for offset, (stop, idx) in enumerate(zip(stops, indices)):
        prev_equity, prev_balance = equity, balance
        if idx >= 0:
            balance = int(run["balance_curve"][idx])
            equity = int(run["curve"][idx])
            if offset == len(stops) - 1 and idx == len(minutes) - 1 and position:
                equity = balance + round(position["floating_points"] * 100) * qty_oz

        first = cursor
        wins = 0
        while cursor < len(trades) and trades[cursor]["exit_ts"] < stop:
            wins += int(trades[cursor]["points"] > 0)
            cursor += 1
        closed = cursor - first
        # The first trade yet to close (or the final open position) is the
        # only possible holding. This also counts flat-to-flat intraminute fills.
        pending = trades[cursor] if cursor < len(trades) else position
        side = pending["side"] if pending and pending["entry_ts"] < stop else "FLAT"
        opened = closed + int(side != "FLAT") - int(holding)
        holding = side != "FLAT"

        rows.append(
            dict(
                date=(_EPOCH + timedelta(days=first_day + offset)).isoformat(),
                opened=opened,
                closed=closed,
                wins=wins,
                closed_points=(balance - prev_balance) / (100 * qty_oz),
                floating_points=(equity - balance) / (100 * qty_oz),
                opening_float_points=(prev_equity - prev_balance) / (100 * qty_oz),
                net_points=(equity - prev_equity) / (100 * qty_oz),
                net_usd=(equity - prev_equity) / 100,
                end_equity=equity / 100,
                ending_side=side,
            )
        )
    rows.reverse()
    return rows
