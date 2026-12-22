"""Reading an hourly weather column at any instant. Pure, no Home Assistant."""

from __future__ import annotations

import math
from datetime import datetime
from typing import List, Optional, Sequence, TypeGuard


def is_finite(v: object) -> TypeGuard[float]:
    return isinstance(v, (int, float)) and math.isfinite(v)


def series_epochs(times: Sequence[datetime]) -> List[float]:
    """The epoch-ms axis for an hourly series, computed once so callers can reuse it across many
    ``sample_series`` lookups instead of rebuilding it (thousands of ``.timestamp()`` calls) each time."""
    return [t.timestamp() * 1000.0 for t in times]


def sample_series(
    times: Sequence[datetime],
    values: Sequence[Optional[float]],
    ms: float,
    epochs: Optional[List[float]] = None,
) -> Optional[float]:
    """Linearly interpolate an hourly field (cloud, temperature, ...) at epoch-ms ``ms``,
    guarding gaps at either end and missing samples in the bracket. ``epochs`` may be supplied
    (``series_epochs(times)``) to avoid rebuilding the axis on every call."""
    if epochs is None:
        epochs = series_epochs(times)
    if not epochs:
        return None
    if ms <= epochs[0]:
        return values[0] if (len(values) > 0 and is_finite(values[0])) else None
    if ms >= epochs[-1]:
        last = values[len(epochs) - 1] if len(epochs) - 1 < len(values) else None
        return last if is_finite(last) else None
    # Bracket.
    lo, hi = 0, len(epochs) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if epochs[mid] <= ms:
            lo = mid
        else:
            hi = mid
    a = values[lo] if lo < len(values) else None
    b = values[hi] if hi < len(values) else None
    if a is None or not math.isfinite(a):
        return b if (b is not None and math.isfinite(b)) else None
    if b is None or not math.isfinite(b):
        return a
    f = (ms - epochs[lo]) / (epochs[hi] - epochs[lo])
    return a + (b - a) * f
