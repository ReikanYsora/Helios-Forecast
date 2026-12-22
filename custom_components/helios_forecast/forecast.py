"""Forecast assembly: weather interpolation, per-bucket PV watts, daily kWh.

Walks the horizon at a sub-hourly step, interpolates the hourly Open-Meteo weather between samples with
a moving cursor (so the magnitude stays smooth at any cadence), computes the
weighted PV percentage, maps it to watts (x kWp x 10 x snow), and clips at the
inverter cap. ``pv_w`` applies the learned per-sky-cell residual ratio when a
map is given (else it equals ``pv_raw_w``, the pure physical model); the
analog blend on top of that lives in the sibling ``analog`` module.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Dict, List, Optional

from .openmeteo import WeatherSeries
from .solar.geometry import sun_position
from .solar.snow import layout_snow_factors
from .solar.power import PvLayout, WeatherSample, compute_pv_power_per_array
from .solar.residual import SkyResidualMap, sample_sky_residual

INF = float("inf")


@dataclass(frozen=True)
class ForecastPoint:
    """One forecast bucket. pv_w is the chosen forecast (analog-blended when enough
    history exists, else the residual-corrected physical model). pv_raw_w is the pure
    physical model. pv_p10 / pv_p90 are the analog uncertainty band, None when the
    analog support is too thin to surface one."""

    t: datetime
    pv_w: float
    pv_raw_w: float
    pv_p10: Optional[float] = None
    pv_p90: Optional[float] = None
    # Weather at this bucket, surfaced so the card can correlate a production dip with the
    # irradiance / cloud at that exact instant when scrubbing (already computed for the model).
    ghi: Optional[float] = None
    cloud: Optional[float] = None
    # What the sun offers at this bucket when the installation has no room for all of it (limits.py): pv_w is then
    # what it will use. None when nothing holds it back, or no limit is configured.
    pv_potential_w: Optional[float] = None


def _check_power_limit(watts: float) -> None:
    if math.isnan(watts) or watts < 0:
        raise ValueError("Hardware power limit must be nonnegative or positive infinity")


def hardware_power_limit_w(layout: PvLayout, inverter_max_w: float = INF) -> float:
    """Combined hardware ceiling, independent of today's irradiance or learned ratios.

    An uncapped producing line contributes infinity: its nameplate or present raw
    output is not an inverter limit. Zero-share lines cannot produce. The entry cap
    still applies when no complete per-line layout is available.
    """
    _check_power_limit(inverter_max_w)
    if not layout.orientations or len(layout.shares) != len(layout.orientations):
        return inverter_max_w
    total = 0.0
    for i, share in enumerate(layout.shares):
        if not math.isfinite(share) or share < 0:
            raise ValueError("PV layout shares must be finite and nonnegative")
        if share == 0:
            continue
        cap = layout.caps[i] if i < len(layout.caps) else INF
        _check_power_limit(cap)
        total += cap
    return min(inverter_max_w, total)


def limit_forecast_power(point: ForecastPoint, hardware_max_w: float = INF) -> ForecastPoint:
    """Bound the final forecast and existing bands without inventing uncertainty.

    Raw watts remain the physical reference for analog ratios; they are not a
    substitute for an explicit hardware ceiling.
    """
    _check_power_limit(hardware_max_w)
    if hardware_max_w == INF:
        return point
    return replace(
        point,
        pv_w=min(point.pv_w, hardware_max_w),
        pv_p10=min(point.pv_p10, hardware_max_w) if point.pv_p10 is not None else None,
        pv_p90=min(point.pv_p90, hardware_max_w) if point.pv_p90 is not None else None,
    )


def forecast_point_dict(p: ForecastPoint) -> Dict[str, object]:
    """One forecast bucket in the response/attribute shape shared by the get_forecast service
    and the power_now sensor's `forecast` attribute: watts and the P10/P90 band rounded to 2 dp
    (null when the analog support is too thin to surface a band)."""
    return {
        "datetime": p.t.isoformat(),
        "watts": round(p.pv_w, 2),
        "p10": round(p.pv_p10, 2) if p.pv_p10 is not None else None,
        "p90": round(p.pv_p90, 2) if p.pv_p90 is not None else None,
    }


def lerp_plain(a: float, b: float, f: float) -> float:
    return a + (b - a) * f


def lerp_rad(a: Optional[float], b: Optional[float], f: float) -> Optional[float]:
    """Interpolate an irradiance field, guarding the missing / negative case."""
    if a is None or not math.isfinite(a) or a < 0:
        return b if (b is not None and math.isfinite(b) and b >= 0) else None
    if b is None or not math.isfinite(b) or b < 0:
        return a
    return a + (b - a) * f


def lerp_finite(a: Optional[float], b: Optional[float], f: float) -> Optional[float]:
    """Interpolate a temp / wind / snow field, guarding the missing case."""
    if a is None or not math.isfinite(a):
        return b if (b is not None and math.isfinite(b)) else None
    if b is None or not math.isfinite(b):
        return a
    return a + (b - a) * f


def _at(arr: List, i: int) -> Optional[float]:
    return arr[i] if 0 <= i < len(arr) else None


def _sum_arrays(pcts: List[float], layout: PvLayout, snow: List[float], ratio: float) -> tuple[float, float]:
    """Per-array watts (``pct * kWp * 10 * snow``, its own snow), each clipped at its OWN inverter cap, then summed. Returns
    ``(raw, corrected)``; corrected also applies the learned sky ratio. With no per-array caps the clips are all INF,
    so the sum reduces to the plain total; a single-element ``pcts`` (fallback layout) reproduces it too."""
    orientations = layout.orientations
    if not orientations or len(pcts) != len(orientations):
        base = pcts[0] * layout.total_kwp * 10.0 * snow[0]
        return max(0.0, base), max(0.0, base * ratio)
    raw = 0.0
    corrected = 0.0
    for i, pct_i in enumerate(pcts):
        watts = pct_i * layout.shares[i] * layout.total_kwp * 10.0 * snow[i]
        cap = layout.caps[i] if i < len(layout.caps) else INF
        raw += min(cap, max(0.0, watts))
        corrected += min(cap, max(0.0, watts * ratio))
    return raw, corrected


def build_forecast_series(
    weather: WeatherSeries,
    layout: PvLayout,
    home_lat: float,
    home_lon: float,
    *,
    inverter_max_w: float = INF,
    start: datetime,
    end: datetime,
    step_minutes: int = 15,
    residual_map: Optional[SkyResidualMap] = None,
) -> List[ForecastPoint]:
    """Forecast watt curve over [start, end). pv_w applies the learned residual
    ratio when a map is given (else equals pv_raw_w), pv_raw_w is the pure model."""
    step = timedelta(minutes=step_minutes)
    times = weather.times
    epochs = [t.timestamp() for t in times]

    points: List[ForecastPoint] = []
    if not times:
        return points

    # Open-Meteo answers whole UTC days while the caller's horizon runs on local midnights, so at a
    # negative offset the tail of the last day sits past the final sample. Stop there: the bracket
    # below would otherwise collapse onto that sample and hold it forward, which reads as an
    # ordinary forecast because the sun geometry on top of it is still right. The last sample
    # describes the hour beginning on it, hence the hour of slack.
    limit = min(end.astimezone(timezone.utc), times[-1].astimezone(timezone.utc) + timedelta(hours=1))

    snow_by_array = layout_snow_factors(weather, layout)
    wi = 0
    # Advance in elapsed time: local arithmetic skips the autumn fold and
    # invents spring-gap wall times. Convert only the published timestamp back.
    t = start.astimezone(timezone.utc)
    while t < limit:
        t_ms = t.timestamp()
        # Bracket between two hourly weather samples, moving cursor (ascending t).
        while wi < len(times) - 1 and epochs[wi + 1] <= t_ms:
            wi += 1
        i0 = wi
        i1 = min(len(times) - 1, wi + 1)
        t0 = epochs[i0]
        t1 = epochs[i1]
        f = max(0.0, min(1.0, (t_ms - t0) / (t1 - t0))) if t1 > t0 else 0.0

        cloud = lerp_finite(_at(weather.cloud, i0), _at(weather.cloud, i1), f)
        sample = WeatherSample(
            cloud=cloud if cloud is not None else 0.0,
            ghi=lerp_finite(_at(weather.shortwave, i0), _at(weather.shortwave, i1), f),
            direct=lerp_rad(_at(weather.direct, i0), _at(weather.direct, i1), f),
            diffuse=lerp_rad(_at(weather.diffuse, i0), _at(weather.diffuse, i1), f),
            temp=lerp_finite(_at(weather.temp, i0), _at(weather.temp, i1), f),
            wind=lerp_finite(_at(weather.wind, i0), _at(weather.wind, i1), f),
        )

        pcts = compute_pv_power_per_array(t, home_lat, home_lon, sample, layout)
        snow = [lerp_plain(factors[i0], factors[i1], f) for factors in snow_by_array]
        if residual_map is not None:
            sun = sun_position(t, home_lat, home_lon)
            ratio = sample_sky_residual(residual_map, sun.azimuth, sun.altitude)
        else:
            ratio = 1.0
        # Each array is clipped at its own cap before summing; the entry-level cap then bounds the combined total.
        raw_w, corrected_w = _sum_arrays(pcts, layout, snow, ratio)
        if math.isfinite(raw_w):
            raw_clamped = min(inverter_max_w, max(0.0, raw_w))
            corrected = min(inverter_max_w, max(0.0, corrected_w))
            points.append(
                ForecastPoint(
                    t=t.astimezone(start.tzinfo),
                    pv_w=corrected,
                    pv_raw_w=raw_clamped,
                    ghi=sample.ghi,
                    cloud=sample.cloud,
                )
            )
        t += step

    return points


def integrate_daily_kwh(
    points: List[ForecastPoint],
    step_minutes: int,
    day_tz: Optional[tzinfo] = None,
) -> Dict[str, float]:
    """Sum the watt curve into kWh per calendar day (ISO date string keys).

    Each bucket contributes ``pv_w * step_hours / 1000``. ``day_tz`` sets the day
    boundary (defaults to UTC); the coordinator passes Home Assistant's local zone
    so today / tomorrow land on the user's midnight.
    """
    step_h = step_minutes / 60.0
    tz = day_tz or timezone.utc
    totals: Dict[str, float] = {}
    for p in points:
        day = p.t.astimezone(tz).date().isoformat()
        totals[day] = totals.get(day, 0.0) + p.pv_w * step_h / 1000.0
    return totals
