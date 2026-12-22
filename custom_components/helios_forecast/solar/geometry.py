"""Solar position math.

Pure functions, no Home Assistant imports. The low-precision almanac formulas
of the US Naval Observatory: about a hundredth of a degree through this century, for the same few
operations as the school formula they replace. That one, a sine of the day of the year, left the sun up to
1 degree too low around both equinoxes, and at a low sun the light a tilted panel receives goes with the
inverse of the height.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from functools import lru_cache
from typing import NamedTuple

_D = math.pi / 180.0
_J2000 = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)


class SunPosition(NamedTuple):
    """Sun altitude and azimuth in degrees, azimuth clockwise from north."""

    altitude: float
    azimuth: float


# Memoised: the position is fully determined by (moment, lat, lon), and the past hours are recomputed
# on every 30-minute refresh (the archive, the analog library, the enrich pass) with identical
# arguments, so caching turns thousands of repeat trig computations per refresh into dict lookups. The
# cache is thread-safe (lru_cache locks), which matters once the compute runs in an executor.
@lru_cache(maxsize=8192)
def sun_position(moment: datetime, lat: float, lon: float) -> SunPosition:
    """Sun altitude / azimuth at a UTC instant for a lat/lon point.

    ``moment`` is read in UTC; a naive datetime is assumed to already be UTC.
    Both returned values are in degrees, azimuth measured clockwise from north.
    """
    when = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)

    hour = when.hour + when.minute / 60.0 + when.second / 3600.0

    # Days since J2000.0, then the sun along the ecliptic: mean longitude, mean anomaly, true longitude.
    n = (when - _J2000).total_seconds() / 86_400.0
    mean_lon = (280.460 + 0.9856474 * n) % 360.0
    anomaly = _D * (357.528 + 0.9856003 * n)
    ecliptic = _D * (mean_lon + 1.915 * math.sin(anomaly) + 0.020 * math.sin(2.0 * anomaly))
    obliquity = _D * (23.439 - 0.0000004 * n)

    decl = math.asin(math.sin(obliquity) * math.sin(ecliptic)) / _D
    right_ascension = math.atan2(math.cos(obliquity) * math.sin(ecliptic), math.cos(ecliptic)) / _D
    # Equation of time, minutes: the mean sun against the true one.
    eot = 4.0 * ((mean_lon - right_ascension + 180.0) % 360.0 - 180.0)

    # Hour angle normalised to [-180, 180] so its sign reliably marks AM vs PM
    # at longitudes far from Greenwich (without this, NYC / Tokyo / Sydney land
    # the azimuth up to 180 deg off).
    ha = 15.0 * (hour + lon / 15.0 + eot / 60.0 - 12.0)
    ha = ((ha + 180.0) % 360.0 + 360.0) % 360.0 - 180.0

    sin_a = math.sin(_D * lat) * math.sin(_D * decl) + math.cos(_D * lat) * math.cos(_D * decl) * math.cos(_D * ha)
    alt = math.asin(max(-1.0, min(1.0, sin_a))) / _D
    cos_alt = math.cos(alt * _D)
    cos_lat = math.cos(_D * lat)
    # At the poles (lat exactly +/-90) cos_lat is also ~0, so the guard on cos_alt alone is not enough to
    # keep the denominator off zero; fall back to the same "azimuth undefined" 0.0 the cos_alt guard uses.
    cos_az = (
        (math.sin(_D * decl) - math.sin(_D * lat) * sin_a) / (cos_lat * cos_alt)
        if cos_alt > 1e-4 and abs(cos_lat) > 1e-4
        else 0.0
    )
    az = math.acos(max(-1.0, min(1.0, cos_az))) / _D
    if ha > 0:
        az = 360.0 - az

    return SunPosition(altitude=alt, azimuth=az)
