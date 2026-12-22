"""The sun positions the tests are held to, from an independent source: astral, NOAA's equations.

    python tests/fixtures/_gen_sun_position.py > tests/fixtures/sun_position.json

Home Assistant ships astral, so any environment that runs the integration can regenerate them.
"""

import json
from datetime import datetime, timezone

from astral import Observer
from astral.sun import azimuth, elevation

HOMES = {
    "paris": (48.8566, 2.3522),
    "brisbane": (-27.47, 153.02),
    "nyc": (40.7128, -74.006),
    "tokyo": (35.68, 139.7),
    "sydney": (-33.87, 151.21),
    "equator": (0.0, 0.0),
    "oslo": (59.91, 10.75),
    "anchorage": (61.2, -149.9),
}

rows = []
for home, (lat, lon) in HOMES.items():
    for month in range(1, 13):
        for hour in (0, 6, 9, 12, 15, 18):
            moment = datetime(2026, month, 15, hour, tzinfo=timezone.utc)
            seen_from = Observer(lat, lon)
            rows.append(
                {
                    "home": home,
                    "at": moment.isoformat(),
                    "lat": lat,
                    "lon": lon,
                    "altitude": round(elevation(seen_from, moment, with_refraction=False), 4),
                    "azimuth": round(azimuth(seen_from, moment), 4),
                }
            )
print("[\n" + ",\n".join(json.dumps(row) for row in rows) + "\n]")
