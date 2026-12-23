"""Battery state-of-charge projection.

Walks the PV forecast against the learned consumption profile over the coming hours and
integrates the battery's charge. The default arbitration is the universal one: surplus
(PV above the house load) charges the battery, a deficit discharges it to cover the house,
each bounded by the configured charge / discharge power and the usable capacity. Round-trip
losses are split evenly across the two sides.

Charge and discharge windows the owner programmed (a cheap or free tariff, a peak to cover)
are followed when they are given as schedules; a vendor's own logic is invisible from the
outside and is not guessed. The same walk says, step by step, how much production the
installation has room for: what the house uses, what the battery still takes, what the grid
accepts. That is what limits.py holds the forecast under. It carries no charge command, only
the predicted curve. Pure functions, no Home Assistant.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Callable, Dict, List, Optional

from .config import BatteryConfig, GridLimits
from .consumption import ConsumptionProfile
from .forecast import ForecastPoint


@dataclass(frozen=True)
class BatterySocPoint:
    """One projected point: the battery state of charge (percent) at time ``t``."""

    t: datetime
    soc: float


@dataclass(frozen=True)
class Step:
    """One step of the walk: the battery's level at its end, and the production there is room for."""

    t: datetime
    soc: float
    room_w: float


# A programmed charge or discharge, without a power limit to go by: a battery is commonly emptied in two hours.
_DEFAULT_C_RATE = 0.5

Window = Callable[[datetime], bool]


# Levels this close are the same level: a battery that fills on both days of the horizon reaches 99.8 % on one
# and 100 % on the other, by turns.
_SAME_LEVEL_PCT = 1.0


def soc_extreme(points: List[BatterySocPoint], which: str) -> tuple[float, datetime]:
    """The lowest ("min") or highest ("max") projected level, and the first instant it is as good as reached.

    The first, not the exact one: between two days that end up equally full, the exact maximum went back and
    forth at every refresh, and the time shown with it (#100).
    """
    pick = min if which == "min" else max
    level = pick(p.soc for p in points)
    return level, next(p.t for p in points if abs(p.soc - level) <= _SAME_LEVEL_PCT)


def project_battery_soc(
    config: BatteryConfig,
    start_soc_frac: float,
    points: List[ForecastPoint],
    profile: ConsumptionProfile,
    *,
    now: datetime,
    tz: tzinfo,
    horizon_hours: float = 24.0,
    step_minutes: int = 15,
    charging: Optional[Window] = None,
    discharging: Optional[Window] = None,
) -> List[BatterySocPoint]:
    """Project the SoC forward from ``start_soc_frac`` over ``horizon_hours``: ``walk`` read for its levels.

    Empty when the battery is unusable or no points fall in the window.
    """
    if config.capacity_kwh <= 0:
        return []
    steps = walk(
        config,
        start_soc_frac,
        points,
        profile,
        now=now,
        tz=tz,
        horizon_hours=horizon_hours,
        step_minutes=step_minutes,
        charging=charging,
        discharging=discharging,
    )
    return [BatterySocPoint(t=step.t, soc=step.soc) for step in steps]


def walk(
    config: Optional[BatteryConfig],
    start_soc_frac: float,
    points: List[ForecastPoint],
    profile: ConsumptionProfile,
    *,
    now: datetime,
    tz: tzinfo,
    horizon_hours: float,
    step_minutes: int = 15,
    limits: GridLimits = GridLimits(),
    charging: Optional[Window] = None,
    discharging: Optional[Window] = None,
) -> List[Step]:
    """Walk the production against the house, step by step, over ``horizon_hours``.

    Steps through the forecast points inside [now, now + horizon] at their native cadence:
    per step, PV minus the profile's consumption is charged into (or discharged out of) the
    battery, clamped to [min reserve, highest level] and to the charge / discharge power. Inside a
    programmed window the battery charges from the grid, or empties, at its full power whatever the
    sun does. ``config`` None is an installation without a battery.

    ``step_minutes`` is the declared cadence, used only for the last step, which has no successor
    to measure against; every other step lasts the real time to the next point.
    """
    cap_wh = config.capacity_kwh * 1000.0 if config is not None else 0.0
    min_wh = config.min_soc_frac * cap_wh if config is not None else 0.0
    max_wh = config.max_soc_frac * cap_wh if config is not None else 0.0
    max_charge_w = config.max_charge_w if config is not None else 0.0
    max_discharge_w = config.max_discharge_w if config is not None else 0.0
    # Split the round-trip loss evenly: a full cycle in and back out keeps `efficiency`.
    side_eff = math.sqrt(config.efficiency) if config is not None else 1.0
    end = now + timedelta(hours=horizon_hours)

    # The charge the battery actually holds, not the reserve. A battery sitting under its reserve,
    # after an outage or a manual discharge, was read up to it and the whole chart then started
    # above the level the house can see on the inverter.
    soc_wh = min(cap_wh, max(0.0, start_soc_frac * cap_wh))
    out: List[Step] = []
    # One point per real instant, in real order. The forecast series is built on the local clock, so
    # on the day daylight saving moves the clock forward it names four quarter-hours that never
    # happen, and those land on the very instants of the four that follow: the series is not even
    # ascending in real time. Keying on the POSIX timestamp keeps, of each pair, the one a clock in
    # the house would show, so no instant is integrated twice.
    by_instant: Dict[float, ForecastPoint] = {}
    for p in sorted((p for p in points if now <= p.t < end), key=lambda p: p.t.timestamp()):
        by_instant[p.t.timestamp()] = p
    window = list(by_instant.values())

    for i, point in enumerate(window):
        # A step lasts the real time to the next point, off the timestamps again. Subtracting the
        # datetimes would not do: two aware datetimes sharing one tzinfo subtract on the wall clock,
        # so the hour daylight saving adds in autumn would be integrated as an ordinary quarter of
        # an hour and a whole hour of house load would go missing. The last step has no successor to
        # measure against and falls back on the declared cadence.
        if i + 1 < len(window):
            dt_h = (window[i + 1].t.timestamp() - point.t.timestamp()) / 3600.0
        else:
            dt_h = step_minutes / 60.0
        local = point.t.astimezone(tz)
        load_w = profile.at(local)
        # What the battery can still take in over this step, at its terminals. A level above the highest one
        # allowed, reached by hand or before the setting changed, holds and takes nothing.
        space_w = max(0.0, max_wh - soc_wh) / side_eff / dt_h if dt_h > 0 else 0.0
        takes_w = min(max_charge_w, space_w)
        # Behind an AC limit the house only gets that much of the sun, and the battery has the rest to itself.
        net_w = point.pv_w - min(load_w, limits.ac_w)
        if charging is not None and charging(local):
            power_w = max_charge_w if math.isfinite(max_charge_w) else cap_wh * _DEFAULT_C_RATE
            soc_wh += min(power_w, space_w) * dt_h * side_eff
        elif discharging is not None and discharging(local):
            power_w = max_discharge_w if math.isfinite(max_discharge_w) else cap_wh * _DEFAULT_C_RATE
            # Into the house and what the grid accepts, after the sun: a battery has nowhere else to empty itself.
            power_w = min(power_w, max(0.0, min(limits.ac_w, load_w + limits.export_w) - point.pv_w))
            soc_wh -= min(power_w * dt_h / side_eff, max(0.0, soc_wh - min_wh))
        elif net_w >= 0.0:
            # Surplus charges the battery, capped by the charge power and the room left.
            soc_wh += min(net_w, takes_w) * dt_h * side_eff
        else:
            # Deficit discharges it, capped by the discharge power and the usable charge above the
            # reserve. Below the reserve there is nothing to draw and the level holds where it is:
            # floored to the reserve instead, the projection would hand back energy that is not there.
            terminal_wh = min(-net_w, max_discharge_w) * dt_h
            soc_wh -= min(terminal_wh / side_eff, max(0.0, soc_wh - min_wh))
        level = round(soc_wh / cap_wh * 100.0, 2) if cap_wh > 0 else 0.0
        out.append(Step(t=point.t, soc=level, room_w=takes_w + min(limits.ac_w, load_w + limits.export_w)))
    return out
