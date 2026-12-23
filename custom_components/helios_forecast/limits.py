"""The installation's own limits, applied forward (#58).

The forecast learns the sky: what the panels could deliver. On an installation that may not export, or whose
inverter passes less than its panels make, part of that has nowhere to go once the battery is full, and the inverter
holds the panels back. These functions take the forecast from what the sun offers to what the installation will
use, and keep what is lost on the way, which is what an owner wants to know before turning the dishwasher on (#80).

The room comes from the battery walk (battery.walk), so it opens and closes with the projected level. It rests on
the average consumption of that hour of the week: it is an estimate, and reads as one.

Pure functions, no Home Assistant.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time
from typing import Dict, List, Mapping, Optional, Sequence

from .battery import Step, Window
from .forecast import ForecastPoint
from .solar.residual import ProductionBucket

# The point in progress began less than a step ago.
_IN_PROGRESS_S = 15 * 60

_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def hold_to_room(points: List[ForecastPoint], steps: Sequence[Step], now: datetime) -> List[ForecastPoint]:
    """The points held under the room there is for them, each keeping what the sun offered in ``pv_potential_w``.

    The band follows: its high side cannot be delivered either. A point the walk did not reach is left alone. The
    walk starts at the first point still to come, so the one in progress, the "now" of every sensor, takes the
    room of that first step.
    """
    room = {step.t.timestamp(): step.room_w for step in steps}
    if steps:
        begun = max((p.t.timestamp() for p in points if p.t <= now), default=None)
        if begun is not None and now.timestamp() - begun < _IN_PROGRESS_S:
            room.setdefault(begun, steps[0].room_w)
    return [_held(p, room.get(p.t.timestamp())) for p in points]


def hold_to_measured(points: List[ForecastPoint], production: Sequence[ProductionBucket]) -> List[ForecastPoint]:
    """The hours already gone, held to what was measured where the inverter was known to be held back.

    Today's total is made of them too, and there the loss is not a projection any more.
    """
    held = {int(b.start_ms): b.kwh * 1000.0 for b in production if b.curtailed}
    out: List[ForecastPoint] = []
    for p in points:
        hour_ms = int(p.t.timestamp() // 3600) * 3_600_000
        out.append(_held(p, held.get(hour_ms)))
    return out


def _held(p: ForecastPoint, room_w: Optional[float]) -> ForecastPoint:
    if room_w is None:
        return p
    return replace(
        p,
        pv_w=min(p.pv_w, room_w),
        pv_p10=None if p.pv_p10 is None else min(p.pv_p10, room_w),
        pv_p90=None if p.pv_p90 is None else min(p.pv_p90, room_w),
        pv_potential_w=p.pv_w,
    )


def lost_w(p: ForecastPoint) -> float:
    """What the installation has no room for at this point, 0 when nothing holds it back."""
    return 0.0 if p.pv_potential_w is None else max(0.0, p.pv_potential_w - p.pv_w)


def window_from_schedule(week: Mapping[str, Sequence[Mapping[str, object]]]) -> Optional[Window]:
    """A test for "is this instant inside", from the week a schedule helper describes, None when it is empty.

    ``{"monday": [{"from": "11:00:00", "to": "14:00:00"}], ...}``, the times as text or as ``time``. A block that
    runs to the end of the day ends on 24:00, or on 00:00 for the versions that write it so.
    """
    blocks: Dict[int, List[tuple[int, int]]] = {}
    for index, day in enumerate(_DAYS):
        for block in week.get(day) or []:
            start, end = _seconds(block.get("from")), _seconds(block.get("to"))
            if start is None or end is None:
                continue
            blocks.setdefault(index, []).append((start, end if end > 0 else 86_400))
    if not blocks:
        return None

    def inside(local: datetime) -> bool:
        second = local.hour * 3600 + local.minute * 60 + local.second
        return any(start <= second < end for start, end in blocks.get(local.weekday(), []))

    return inside


def _seconds(value: object) -> Optional[int]:
    if isinstance(value, time):
        return value.hour * 3600 + value.minute * 60 + value.second
    try:
        parts = [int(float(part)) for part in str(value).split(":")]
    except ValueError:
        return None
    if not 2 <= len(parts) <= 3:
        return None
    return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) == 3 else 0)
