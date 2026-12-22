"""How much of each panel is under snow, hour by hour.

Snow on the ground says little about snow on a roof: a pitched panel sheds it within a few days while the
ground stays white for weeks. Reading the ground, the forecast stayed three to thirteen times too low
for as long as any snow lay around the house. This follows the panel instead, in the shape NREL gave the
question (Marion et al. 2013, the model pvlib ships): a snowfall covers the panel, then the snow slides,
faster the steeper the panel, in every hour mild or sunny enough for it. What does not slide melts where it lies, which is
all a flat panel has to count on.

Pure functions, no Home Assistant.
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence

from ..openmeteo import WeatherSeries
from .power import PvLayout

# A snowfall that covers a panel: this many centimetres within this many hours.
FALL_CM = 1.0
FALL_WINDOW_H = 6
# Below this ground depth, with nothing falling, there is no snow left anywhere, the panels included.
GROUND_CLEAR_M = 0.005
# Snow slides when the air is warmer than the irradiance divided by this: from 0 degC in the dark, from
# -5 degC under 400 W/m2, because the sun warms the panel through the snow.
SLIDE_IRRADIANCE_PER_C = -80.0
# Share of the panel uncovered per sliding hour, times the sine of the tilt. A quarter of NREL's figure for roofs. Measured
# on ninety installations of the public benchmark, drawn at random north of 46 degrees, over their 211 days of white
# ground: against the ground rule it replaces, the bias goes from -0.20 to -0.07 kWh per kWp a day, and the days forecast
# far too low from 18 to 12 %. Faster slides trade those for days far too high, one for one or worse.
SLIDE_PER_HOUR = 0.05
# Snow melted in an hour by each degree above freezing, in centimetres of fresh snow: the usual degree-day factor, four
# millimetres of water a day per degree, in snow a tenth as dense as water.
MELT_CM_PER_DEGREE_HOUR = 4.0 / 24.0
# A tracker spends part of every day steep, wherever it is parked.
TRACKER_TILT_DEG = 45.0
# What a fully covered panel still delivers.
SNOW_MIN_FACTOR = 0.1
# An hour below this is about the snow, not about the sky, and teaches the learners nothing.
LEARNABLE_FACTOR = 0.95


def _number(values: Sequence[Optional[float]], i: int) -> Optional[float]:
    v = values[i] if 0 <= i < len(values) else None
    return v if v is not None and math.isfinite(v) else None


def snow_factors(
    snowfall_cm: Sequence[Optional[float]],
    depth_m: Sequence[Optional[float]],
    air_temp_c: Sequence[Optional[float]],
    irradiance_wm2: Sequence[Optional[float]],
    tilt_deg: float,
) -> List[float]:
    """Production factor in [SNOW_MIN_FACTOR, 1] for each hour, for a panel at ``tilt_deg``.

    A series that begins on white ground begins with a covered panel, which sheds from there. Unknown air is
    treated as cold and unknown irradiance as none, so neither makes snow slide; an unknown depth is not
    a clear ground.
    """
    slide = SLIDE_PER_HOUR * math.sin(math.radians(max(0.0, min(90.0, tilt_deg))))
    start = _number(depth_m, 0)
    covered = 1.0 if start is not None and start >= GROUND_CLEAR_M else 0.0
    lying_cm = start * 100.0 if start is not None and covered else 0.0
    out: List[float] = []
    for i in range(len(depth_m)):
        falling = _number(snowfall_cm, i) or 0.0
        if falling > 0.0:
            lying_cm += falling
            recent = sum(_number(snowfall_cm, j) or 0.0 for j in range(max(0, i - FALL_WINDOW_H + 1), i + 1))
            if recent >= FALL_CM:
                covered = 1.0
        else:
            depth = _number(depth_m, i)
            if depth is not None and depth < GROUND_CLEAR_M:
                covered = lying_cm = 0.0
        air = _number(air_temp_c, i)
        if air is not None and air > 0.0:
            lying_cm = max(0.0, lying_cm - air * MELT_CM_PER_DEGREE_HOUR)
        if lying_cm <= 0.0:
            covered = 0.0
        if covered > 0.0:
            if air is not None and air > max(0.0, _number(irradiance_wm2, i) or 0.0) / SLIDE_IRRADIANCE_PER_C:
                covered = max(0.0, covered - slide)
        out.append(SNOW_MIN_FACTOR + (1.0 - SNOW_MIN_FACTOR) * (1.0 - covered))
    return out


def layout_snow_factors(weather: WeatherSeries, layout: PvLayout) -> List[List[float]]:
    """``snow_factors`` for each array of the layout, in its order; one flat panel when it has none."""
    by_tilt: dict[float, List[float]] = {}
    tilts = [max(o.tilt_deg, TRACKER_TILT_DEG) if o.tracker else o.tilt_deg for o in layout.orientations] or [0.0]
    for tilt in tilts:
        if tilt not in by_tilt:
            by_tilt[tilt] = snow_factors(weather.snowfall, weather.snow, weather.temp, weather.shortwave, tilt)
    return [by_tilt[tilt] for tilt in tilts]


def snowy_hours(weather: WeatherSeries, layout: PvLayout) -> List[bool]:
    """Whether snow holds back any of the arrays, hour by hour."""
    return [min(hour) < LEARNABLE_FACTOR for hour in zip(*layout_snow_factors(weather, layout))]
