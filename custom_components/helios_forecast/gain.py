"""What the learning is worth on this installation: the physics and the final forecast, both against the meter (#109).

The two are written down together, the day before, from the same weather and the same run, and never touched again.
Compared afterwards over the last thirty complete days, they say how much closer the learning brought the
forecast, or that it did not. The final forecast is read before the installation's own limits, which the physics
know nothing of, and a day the inverter was held back scores neither.

Proposed and specified by @Al3xand3r1987. Pure functions, no Home Assistant.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .solar.geometry import sun_position
from .solar.residual import ProductionBucket

# How long a pair is kept, and how far back the comparison looks.
KEEP_DAYS = 90
WINDOW_DAYS = 30
# An hour with the sun above this is one the meter must have reported for the day to count. Below it, an inverter
# that switches itself off at dusk would leave no day complete.
_DAYLIGHT_ALT_DEG = 5.0


@dataclass(frozen=True)
class Pair:
    """The two totals foreseen for one day, kWh, and the installation they were foreseen for."""

    issued_at: str
    raw_kwh: float
    learned_kwh: float
    installation: str


def record(
    pairs: Dict[date, Pair], day: date, raw_kwh: float, learned_kwh: float, now: datetime, installation: str
) -> bool:
    """Write the pair for ``day`` once. False when it is already there, or when either value is unusable."""
    if day in pairs or not all(math.isfinite(v) and v >= 0 for v in (raw_kwh, learned_kwh)):
        return False
    pairs[day] = Pair(now.isoformat(), round(raw_kwh, 3), round(learned_kwh, 3), installation)
    oldest = now.date() - timedelta(days=KEEP_DAYS)
    for gone in [d for d in pairs if d < oldest]:
        del pairs[gone]
    return True


def dump(pairs: Mapping[date, Pair]) -> Dict[str, Any]:
    return {"days": {day.isoformat(): asdict(pair) for day, pair in sorted(pairs.items())}}


def load(stored: Any) -> Dict[date, Pair]:
    """The pairs of a store, what cannot be read of it left out."""
    out: Dict[date, Pair] = {}
    days = stored.get("days") if isinstance(stored, dict) else None
    for key, row in (days if isinstance(days, dict) else {}).items():
        try:
            pair = Pair(
                str(row["issued_at"]), float(row["raw_kwh"]), float(row["learned_kwh"]), str(row["installation"])
            )
            out[date.fromisoformat(key)] = pair
        except (KeyError, TypeError, ValueError):
            continue
    return out


def complete_days(production: Sequence[ProductionBucket], tz: tzinfo, lat: float, lon: float) -> Dict[date, float]:
    """The energy of each local day whose every daylight hour the meter reported and none was held back.

    A day that made nothing is a day like another, as long as the meter said so.
    """
    hours: Dict[int, ProductionBucket] = {int(b.start_ms) // 3_600_000: b for b in production}
    by_day: Dict[date, List[int]] = {}
    for hour in hours:
        by_day.setdefault(datetime.fromtimestamp(hour * 3600, tz).date(), []).append(hour)
    out: Dict[date, float] = {}
    for day, seen in by_day.items():
        first = int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()) // 3600
        after = day + timedelta(days=1)
        last = int(datetime(after.year, after.month, after.day, tzinfo=tz).timestamp()) // 3600
        lit = [
            hour
            for hour in range(first, last)
            if sun_position(datetime.fromtimestamp(hour * 3600 + 1800, timezone.utc), lat, lon).altitude
            > _DAYLIGHT_ALT_DEG
        ]
        if all(hour in hours for hour in lit) and not any(hours[hour].curtailed for hour in seen):
            out[day] = sum(max(0.0, hours[hour].kwh) for hour in seen)
    return out


def compare(pairs: Mapping[date, Pair], actual: Mapping[date, float], today: date, installation: str) -> Dict[str, Any]:
    """Mean absolute error of both over the last WINDOW_DAYS completed days, in kWh a day.

    In kWh, so that a December day of almost nothing does not weigh as much as one of June. Only the days foreseen
    for the installation as it is now: panels added since would make strangers of the others.
    """
    errors = [
        (abs(pair.raw_kwh - actual[day]), abs(pair.learned_kwh - actual[day]))
        for day, pair in pairs.items()
        if day in actual and today - timedelta(days=WINDOW_DAYS) <= day < today and pair.installation == installation
    ]
    out: Dict[str, Any] = {"period_days": WINDOW_DAYS, "valid_days": len(errors)}
    if not errors:
        return {**out, "status": "unavailable"}
    raw = sum(r for r, _ in errors) / len(errors)
    learned = sum(f for _, f in errors) / len(errors)
    improvement: Optional[float] = round(100.0 * (1.0 - learned / raw), 1) if raw > 0 else None
    return {
        **out,
        "raw_mae_kwh": round(raw, 3),
        "learned_mae_kwh": round(learned, 3),
        "gain_kwh_per_day": round(raw - learned, 3),
        "improvement_pct": improvement,
        "days_improved": sum(f < r for r, f in errors),
        "days_worsened": sum(f > r for r, f in errors),
        "days_unchanged": sum(f == r for r, f in errors),
    }
