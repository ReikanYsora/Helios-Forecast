"""Irradiance and PV power.

Pure functions. ``compute_pv_power`` returns 0..100 % of STC for one panel
orientation, built from:

  1. Haurwitz clear-sky GHI, attenuated by a Kasten-Czeplak cloud law, OR the
     supplied measured / forecast GHI when present.
  2. An optional tilt transposition (Liu-Jordan isotropic), or a caller-supplied
     plane-of-array irradiance, with a direct / diffuse split from real
     irradiance when available else cloud-derived.
  3. A NOCT-based linear-wind cell-temperature derate when air temperature is known.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional

from .geometry import sun_position
from .horizon import beam_shading_factor, default_horizon_profile

if TYPE_CHECKING:
    from typing import TypeGuard

_D = math.pi / 180.0

# Cell-temperature model (NOCT, linear wind cooling).
NOCT_CELL_C = 44.0
NOCT_IRRADIANCE = 800.0
NOCT_AIR_REF_C = 20.0
WIND_COOLING_K = 1.5
GAMMA_PMP_PER_C = -0.0035
STC_REF_C = 25.0


Tracker = str  # 'dual-axis' | 'single-axis-h' | 'single-axis-v'


@dataclass(frozen=True)
class PanelOrientation:
    """One co-oriented group of panels. ``tracker`` None means a fixed panel."""

    tilt_deg: float
    azimuth_deg: float
    tracker: Optional[Tracker] = None
    horizon_profile: List[float] = field(default_factory=default_horizon_profile)


@dataclass(frozen=True)
class PvContext:
    """Optional refinements; an empty context reproduces the bare model."""

    air_temp_c: Optional[float] = None
    wind_ms: Optional[float] = None
    shading: bool = False
    ghi_wm2: Optional[float] = None
    direct_wm2: Optional[float] = None
    diffuse_wm2: Optional[float] = None
    poa_wm2: Optional[float] = None


def cell_temperature_c(air_temp_c: float, ghi_wm2: float, wind_ms: float) -> float:
    """Cell temperature in degC, NaN when air temperature is not finite.

    Wind carries away the heat the sun put into the panel, so it works against that rise and cannot
    take the panel below the air around it. Subtracted from the air temperature instead, an overcast
    windy hour returned a cell several degrees colder than ambient and the derate below turned it
    into a production bonus, at the hours with the least sun in them.
    """
    if not math.isfinite(air_temp_c):
        return math.nan
    g = max(0.0, ghi_wm2)
    w = max(0.0, wind_ms) if math.isfinite(wind_ms) else 0.0
    rise = (NOCT_CELL_C - NOCT_AIR_REF_C) / NOCT_IRRADIANCE * g - WIND_COOLING_K * w
    return air_temp_c + max(0.0, rise)


def thermal_derating(cell_temp_c: float) -> float:
    """Multiplicative derate, floored at 0.6, uncapped above (cold-weather gain)."""
    if not math.isfinite(cell_temp_c):
        return 1.0
    return max(0.6, 1.0 + GAMMA_PMP_PER_C * (cell_temp_c - STC_REF_C))


def _supplied(value: Optional[float]) -> TypeGuard[float]:
    """True when an optional irradiance field is present and non-negative."""
    return value is not None and value >= 0


# Everything between the plane of the array and the meter that the optics above do not model:
# soiling, mismatch, wiring, connections, availability, and the inverter's own conversion. PVWatts'
# defaults, 14 % system losses on a 96 % inverter, give 0.825. Measured on the fleet by leaving one
# installation out at a time, the constant asked for is 0.827, which is the same number: without it
# the bare model over-promises by about 40 % and every installation pays for it until its own
# learning has absorbed the difference.
SYSTEM_LOSS_FACTOR = 0.825

# Incidence-angle modifier on the beam component. Glass reflects more of the beam the further it is
# from the normal, which no transposition accounts for. The ASHRAE form with b0 = 0.05 is the
# standard value for a glazed module; the fleet's own four days preferred 0.10, by about one W/kWp
# out of eighty-eight, which is not enough to leave the textbook figure behind. Revisit it on thirty
# clean days rather than on four.
IAM_B0 = 0.05


# What a low sun loses on the way, that no optics above accounts for: roofs, trees and hills on the horizon,
# an inverter far below its rated power, weather models that see too little haze. Measured on 74 installations
# of the public benchmark, the metered share of the model runs 0.31, 0.47, 0.58, 0.66, 0.76, 0.90, 0.98 at 2, 5, 8,
# 10, 18, 28 and 45 degrees, and the same in both hemispheres, spring or autumn. On 256 other installations, it
# takes the bare model from 24 % too high to 2 %. An installation with an open horizon learns its own way back up;
# without this, every new one had to learn all of it alone.
LOW_SUN_LOSS = 0.75
LOW_SUN_SCALE_DEG = 13.0


def low_sun_factor(alt_deg: float) -> float:
    """Share of the modelled output that a typical installation gets at this sun altitude."""
    return 1.0 - LOW_SUN_LOSS * math.exp(-max(0.0, alt_deg) / LOW_SUN_SCALE_DEG)


def _incidence_modifier(cos_theta: float) -> float:
    """Share of the beam that gets through the glass at this incidence, 1 head-on and 0 edge-on."""
    if cos_theta <= 0.0:
        return 0.0
    return max(0.0, min(1.0, 1.0 - IAM_B0 * (1.0 / cos_theta - 1.0)))


def clear_sky_ghi(alt_deg: float) -> float:
    """What a cloudless sky sends on the horizontal at this sun altitude, W/m2 (Haurwitz)."""
    if alt_deg <= 0.0:
        return 0.0
    cos_z = math.sin(alt_deg * _D)
    return 1098.0 * cos_z * math.exp(-0.059 / cos_z)


def cloud_transmission(cloud_cover_pct: float) -> float:
    """Share of the clear sky a cloud cover lets through (Kasten and Czeplak)."""
    return 1.0 - 0.75 * ((max(0.0, min(100.0, cloud_cover_pct)) / 100.0) ** 3.4)


def compute_pv_power(
    moment: datetime,
    lat: float,
    lon: float,
    cloud_cover_pct: float,
    panel: Optional[PanelOrientation] = None,
    ctx: Optional[PvContext] = None,
) -> float:
    """PV output as a percentage of STC (0..100) for one orientation."""
    sun = sun_position(moment, lat, lon)
    alt = sun.altitude
    if alt <= 0:
        return 0.0

    cos_z = math.sin(alt * _D)
    ghi_clear = clear_sky_ghi(alt)
    k_cloud = cloud_transmission(cloud_cover_pct)

    ghi_wm2 = ctx.ghi_wm2 if ctx is not None else None
    ghi_eff = ghi_wm2 if _supplied(ghi_wm2) else ghi_clear * k_cloud

    shading = bool(ctx and ctx.shading)

    if panel is None or (panel.tilt_deg <= 0 and not panel.tracker):
        # Horizontal panel: GHI already is the plane-of-array value. A shaded
        # flat panel keeps only ~25 % (typical clear-sky diffuse fraction).
        poa_eff = ghi_eff * 0.25 if shading else ghi_eff
        if panel is not None and not shading and any(panel.horizon_profile):
            direct = ctx.direct_wm2 if ctx is not None else None
            if _supplied(direct):
                poa_eff -= min(direct, ghi_eff) * (1.0 - beam_shading_factor(alt, sun.azimuth, panel.horizon_profile))
    else:
        beta_deg = panel.tilt_deg
        az_deg = panel.azimuth_deg
        if panel.tracker == "dual-axis":
            beta_deg = 90.0 - alt
            az_deg = sun.azimuth
        elif panel.tracker == "single-axis-h":
            beta_deg = 90.0 - alt
        elif panel.tracker == "single-axis-v":
            az_deg = sun.azimuth

        beta = beta_deg * _D
        d_az = (sun.azimuth - az_deg) * _D
        alt_r = alt * _D

        cos_theta = math.sin(alt_r) * math.cos(beta) + math.cos(alt_r) * math.sin(beta) * math.cos(d_az)
        r_b = max(0.0, cos_theta) / max(0.087, cos_z) if cos_theta > 0 else 0.0

        direct_wm2 = ctx.direct_wm2 if ctx is not None else None
        diffuse_wm2 = ctx.diffuse_wm2 if ctx is not None else None
        if _supplied(direct_wm2) and _supplied(diffuse_wm2) and (direct_wm2 + diffuse_wm2) > 0:
            direct_fraction = direct_wm2 / (direct_wm2 + diffuse_wm2)
        else:
            direct_fraction = max(0.0, min(0.85, (k_cloud - 0.25) / 0.75 * 0.85))
        diffuse_fraction = 1.0 - direct_fraction

        horizon = panel.horizon_profile if panel and panel.horizon_profile else None
        beam_shade = beam_shading_factor(alt, sun.azimuth, horizon)

        direct_poa = 0.0 if shading else ghi_eff * direct_fraction * r_b * _incidence_modifier(cos_theta) * beam_shade
        diffuse_poa = ghi_eff * diffuse_fraction * (1.0 + math.cos(beta)) / 2.0
        ground_poa = ghi_eff * 0.2 * (1.0 - math.cos(beta)) / 2.0

        poa_wm2 = ctx.poa_wm2 if ctx is not None else None
        if _supplied(poa_wm2):
            poa_eff = min(poa_wm2, diffuse_poa + ground_poa) if shading else poa_wm2
        else:
            poa_eff = direct_poa + diffuse_poa + ground_poa

    p_stc = max(0.0, poa_eff / 1000.0)

    if ctx is not None and ctx.air_temp_c is not None and math.isfinite(ctx.air_temp_c):
        t_cell = cell_temperature_c(ctx.air_temp_c, poa_eff, ctx.wind_ms if ctx.wind_ms is not None else 0.0)
        p_stc *= thermal_derating(t_cell)

    return max(0.0, min(100.0, p_stc * low_sun_factor(alt) * SYSTEM_LOSS_FACTOR * 100.0))
