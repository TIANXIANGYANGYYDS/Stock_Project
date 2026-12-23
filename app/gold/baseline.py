"""Native OHLC used by W351582 through 2026-12-15 16:51 Beijing.
Appending new bars leaves the decision warmup unchanged.
"""

import hashlib
import numpy as np

CUT = 1797324720
DIGESTS = {
    60: "56f74358879e42a956478365acb542b8d4535f07ee2d643a60c9a6f09e520c52",
    300: "c9526f8dd9a850a943f9fbde3a4ff28f5b260527cd7c4145319cd30ccc30a3ff",
    900: "d15984506b0ccd7af4285dcb4131169895540c98e6236da5691c992167cdaea9",
    1800: "0911c230867a70f4bd4222b3599e351bdc7325471ee2c2d5136884af52cd9d22",
    3600: "a680b1e93925edde767d52b918d3474be86f4c6baaf7edf24f649bb28b5eac37",
    14400: "f759b5d66ca59306caeea935a5360abc7c7aaba0136c9ed6d43ae4998743217c",
}


def changed_periods(native):
    changed = []
    for sec, digest in DIGESTS.items():
        v = native.get(sec)
        if v is None:
            changed.append(sec)
            continue
        n = np.searchsorted(v["end"], CUT, side="right")
        values = np.column_stack(
            [v[k][:n] for k in ("start", "end", "open", "high", "low", "close")]
        ).astype("<f8")
        if hashlib.sha256(values).hexdigest() != digest:
            changed.append(sec)
    return changed
