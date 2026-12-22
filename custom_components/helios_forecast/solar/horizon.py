"""360-degree horizon shading interpolation and beam attenuation factor.

Pure functions, no Home Assistant imports. A horizon obstacle profile, 24 sectors of 15 degrees typed by
hand or finer when it comes from a terrain model (one value per degree), circular linear azimuth
interpolation, and differentiable sigmoidal direct beam attenuation.
"""

from __future__ import annotations

import math
from typing import List, Optional

HORIZON_SECTORS = 24
# A profile finer than this says nothing more: half a degree is the width of the sun.
MAX_SECTORS = 720
DEFAULT_WIDTH_DEG = 2.0


def default_horizon_profile() -> List[float]:
    """An unshaded 24-sector horizon profile (all 0.0 degrees)."""
    return [0.0] * HORIZON_SECTORS


def interpolate_horizon_elevation(azimuth_deg: float, profile: Optional[List[float]]) -> float:
    """Obstacle elevation angle (degrees) interpolated at azimuth_deg.

    Uses circular linear interpolation across the sectors, evenly spaced clockwise from north, with periodic
    wrapping (360 deg = 0 deg). Unset or invalid profiles return 0.0 deg.
    """
    if not profile or len(profile) < HORIZON_SECTORS:
        return 0.0

    sectors = len(profile)
    az = azimuth_deg % 360.0
    idx_f = az / (360.0 / sectors)
    i0 = math.floor(idx_f) % sectors
    i1 = (i0 + 1) % sectors
    frac = idx_f - math.floor(idx_f)

    h0 = profile[i0]
    h1 = profile[i1]

    if not (math.isfinite(h0) and math.isfinite(h1)):
        return 0.0

    return h0 + (h1 - h0) * frac


def beam_shading_factor(
    solar_alt_deg: float,
    solar_az_deg: float,
    profile: Optional[List[float]],
    width_deg: float = DEFAULT_WIDTH_DEG,
) -> float:
    """Direct beam attenuation factor in [0.0, 1.0].

    Returns 1.0 (unshaded) when profile is unset or all zeroes. Uses a smooth
    sigmoid centered at the interpolated horizon obstacle elevation.
    """
    if solar_alt_deg <= 0.0:
        return 0.0

    if not profile or not any(profile):
        return 1.0

    h_elev = interpolate_horizon_elevation(solar_az_deg, profile)
    if h_elev <= 0.0:
        return 1.0

    w = max(0.1, width_deg)
    # Smooth sigmoid transition: 1.0 well above obstacle, 0.0 well below.
    return 1.0 / (1.0 + math.exp(-(solar_alt_deg - h_elev) / w))


def parse_horizon_profile(value: object) -> List[float]:
    """Parse user-provided horizon input (string of comma-separated floats, list, etc.) into evenly spaced floats.

    Accepts comma-separated strings ("0,0,5,10,...") or numeric lists. Pads inputs shorter than 24 with
    0.0, keeps longer ones as they are (72 values are 5 degrees apart, 360 one), and clamps angles to
    [0.0, 90.0]. A value that does not read counts as 0: dropped, it would turn the rest of the horizon.
    """
    if isinstance(value, str):
        parts = [p.strip() for p in value.strip().strip("[]").rstrip(", ").split(",")] if value.strip("[], ") else []
        raw: List[float] = []
        for p in parts:
            try:
                raw.append(float(p))
            except ValueError:
                raw.append(0.0)
    elif isinstance(value, (list, tuple)):
        raw = []
        for item in value:
            try:
                raw.append(float(item))
            except (TypeError, ValueError):
                raw.append(0.0)
    else:
        return default_horizon_profile()

    out: List[float] = []
    for val in raw[:MAX_SECTORS]:
        if math.isfinite(val):
            out.append(max(0.0, min(90.0, val)))
        else:
            out.append(0.0)

    if len(out) < HORIZON_SECTORS:
        out.extend([0.0] * (HORIZON_SECTORS - len(out)))

    return out
