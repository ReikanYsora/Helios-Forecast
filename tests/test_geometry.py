"""The sun's position, held to astral's (see tests/fixtures/_gen_sun_position.py), and its edges."""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from custom_components.helios_forecast.solar.geometry import sun_position  # noqa: E402

_FIXTURES = json.loads((_REPO_ROOT / "tests" / "fixtures" / "sun_position.json").read_text())

# Half the width of the sun's disc is 0.27 degrees; the formula this one replaced was off by up to 1.
_TOL_DEG = 0.05


def test_the_sun_is_where_astral_puts_it_all_year_round() -> None:
    assert len(_FIXTURES) > 500
    for row in _FIXTURES:
        got = sun_position(datetime.fromisoformat(row["at"]), row["lat"], row["lon"])
        assert abs(got.altitude - row["altitude"]) < _TOL_DEG, row
        # The azimuth turns fast near the zenith: compared as the distance it covers on the sky.
        turn = abs((got.azimuth - row["azimuth"] + 180.0) % 360.0 - 180.0)
        assert turn * math.cos(math.radians(row["altitude"])) < _TOL_DEG, row
        assert 0.0 <= got.azimuth <= 360.0


def test_pole_latitude_does_not_raise() -> None:
    # cos(lat) is ~0 at the poles, the same singularity the existing cos_alt guard handles for the
    # zenith case. Azimuth is mathematically undefined at the exact pole, so the guard must settle on
    # the same 0.0 "undefined" fallback the cos_alt branch already uses (a fixed 90/270 split by the
    # hour-angle sign), rather than the platform-incidental noise dividing by a near-zero-but-nonzero
    # cos(lat) would otherwise produce.
    for lat in (90.0, -90.0):
        am = sun_position(datetime(2026, 6, 21, 0, tzinfo=timezone.utc), lat, 0.0)
        pm = sun_position(datetime(2026, 6, 21, 3, tzinfo=timezone.utc), lat, 0.0)
        assert -90.0 <= am.altitude <= 90.0
        assert am.azimuth == 270.0
        assert pm.azimuth == 90.0


def test_naive_datetime_treated_as_utc() -> None:
    aware = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    naive = datetime(2026, 6, 21, 12)
    assert sun_position(naive, 48.8566, 2.3522) == sun_position(aware, 48.8566, 2.3522)
