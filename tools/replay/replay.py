"""Replay the learning offline, day after day, against what the roof really produced.

Everything the forecast is made of is a pure function, so a day can be re-forecast as the
integration would have forecast it that morning: the sky map and the analog library are
rebuilt from the history available at 06:00 local, then the day is predicted and scored against the
meter. The archived weather stands in for the forecast weather, which removes the weather error
from the picture on purpose: what is measured here is the learning, not Open-Meteo.

Three stages are scored side by side, by sun altitude: the physics alone, with the sky map, and the whole pipeline.
``--set`` changes a constant of the analog stage for one run, so an idea is measured on sixty days before it
is written into the integration.

Usage: python tools/replay/replay.py [--days 30] [--set _W_ALT=3 --set _BANDWIDTH2=0.03]
Data from tools/replay/fetch.mjs, installation from tools/replay/data/installation.json (see README.md).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

from custom_components.helios_forecast import analog  # noqa: E402
from custom_components.helios_forecast.analog import build_library, enrich_points  # noqa: E402
from custom_components.helios_forecast.config import (  # noqa: E402
    inverter_max_w_from_config,
    layout_from_config,
    location_from_config,
)
from custom_components.helios_forecast.forecast import build_forecast_series  # noqa: E402
from custom_components.helios_forecast.openmeteo import WeatherSeries  # noqa: E402
from custom_components.helios_forecast.solar.geometry import sun_position  # noqa: E402
from custom_components.helios_forecast.solar.residual import (  # noqa: E402
    LEARN_DAYS,
    ProductionBucket,
    SkyResidualInput,
    build_sky_residual_map,
    without_catch_ups,
)
from custom_components.helios_forecast.solar.snow import snowy_hours  # noqa: E402

HOUR_MS = 3_600_000
STAGES = ("physics", "with the sky map", "whole pipeline")
BANDS = ("AM 0-15", "AM 15-30", "AM 30+", "PM 30+", "PM 15-30", "PM 0-15", "total")


def read(name: str):
    return json.loads((HERE / "data" / name).read_text(encoding="utf-8"))


def load_weather() -> WeatherSeries:
    rows: Dict[int, Dict[str, float]] = {}
    for field, series in read("weather.json").items():
        for start_ms, mean in series:
            if mean is not None:
                rows.setdefault(int(start_ms), {})[field] = float(mean)
    times = sorted(rows)

    def column(field: str, missing: float) -> List[float]:
        return [rows[t].get(field, missing) for t in times]

    return WeatherSeries(
        times=[datetime.fromtimestamp(t / 1000, tz=timezone.utc) for t in times],
        cloud=list(column("cloud_cover", 0.0)),
        shortwave=list(column("ghi", 0.0)),
        direct=list(column("direct", 0.0)),
        diffuse=list(column("diffuse", 0.0)),
        temp=column("temperature", 15.0),
        wind=column("wind_speed", 0.0),
        snow=column("snow_depth", 0.0),
    )


def band_of(altitude: float, azimuth: float) -> str:
    height = "0-15" if altitude < 15 else "15-30" if altitude < 30 else "30+"
    return f"{'AM' if azimuth < 180 else 'PM'} {height}"


def replay(days: int) -> None:
    home = read("installation.json")
    tz = ZoneInfo(home["time_zone"])
    lat, lon = location_from_config(home, home["latitude"], home["longitude"])
    layout, cap = layout_from_config(home), inverter_max_w_from_config(home)
    weather = load_weather()
    epochs = [t.timestamp() * 1000.0 for t in weather.times]
    snowy = snowy_hours(weather, layout)
    meter = [
        ProductionBucket(float(a), float(b), float(kwh)) for a, b, kwh in read("production.json") if kwh is not None
    ]
    meter = without_catch_ups([b for b in meter if b.kwh >= 0], layout.total_kwp)
    measured = {int(b.start_ms): b.kwh * 1000.0 for b in meter}

    cells = {s: {b: [0, 0.0, 0.0, 0.0] for b in BANDS} for s in STAGES}
    day_errors: Dict[str, List[float]] = {s: [] for s in STAGES}
    inside = total = 0
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    for back in range(days, 0, -1):
        day = today - timedelta(days=back)
        morning = day.replace(hour=6)
        now_ms = morning.timestamp() * 1000.0
        history = [b for b in meter if now_ms - LEARN_DAYS * 24 * HOUR_MS <= b.start_ms and b.end_ms <= now_ms]
        if len(history) < 240:
            continue
        sky = build_sky_residual_map(
            SkyResidualInput(
                lat=lat,
                lon=lon,
                layout=layout,
                production=history,
                inverter_max_w=cap,
                cloud_times=epochs,
                cloud=weather.cloud,
                shortwave=weather.shortwave,
                direct=weather.direct,
                diffuse=weather.diffuse,
                temp=weather.temp,
                wind=weather.wind,
                snowy=snowy,
                now_ms=now_ms,
            )
        )
        mapped = build_forecast_series(
            weather, layout, lat, lon, inverter_max_w=cap, start=day, end=day + timedelta(days=1), residual_map=sky
        )
        library = build_library(history, weather, lat, lon, layout, cap)
        stages = {
            "physics": [replace(p, pv_w=p.pv_raw_w) for p in mapped],
            "with the sky map": mapped,
            "whole pipeline": enrich_points(mapped, library, weather, lat, lon, morning, cap),
        }
        for name, points in stages.items():
            hours: Dict[int, List] = {}
            for p in points:
                hours.setdefault(int(p.t.timestamp() * 1000) // HOUR_MS * HOUR_MS, []).append(p)
            foreseen = made = 0.0
            for start_ms, group in hours.items():
                sun = sun_position(datetime.fromtimestamp((start_ms + HOUR_MS / 2) / 1000, timezone.utc), lat, lon)
                truth = measured.get(start_ms)
                if truth is None or truth <= 0 or sun.altitude <= 0 or start_ms < now_ms:
                    continue
                watts = sum(p.pv_w for p in group) / len(group)
                foreseen, made = foreseen + watts, made + truth
                for band in (band_of(sun.altitude, sun.azimuth), "total"):
                    cell = cells[name][band]
                    cell[0] += 1
                    cell[1] += abs(watts - truth)
                    cell[2] += watts
                    cell[3] += truth
                low, high = (sum(getattr(p, side) or 0.0 for p in group) / len(group) for side in ("pv_p10", "pv_p90"))
                if name == "whole pipeline" and all(p.pv_p10 is not None for p in group):
                    total += 1
                    inside += low <= truth <= high
            if made > 300:
                day_errors[name].append(abs(foreseen - made) / made * 100.0)

    print(f"{days} days, hourly, sun up, meter above zero. Per cell: mean absolute error in W per kWp, and bias.")
    print(" " * 18 + "".join(f"{b:>13}" for b in BANDS) + f"{'day':>9}")
    for name in STAGES:
        line = f"{name:18}"
        for band in BANDS:
            n, error, watts, truth = cells[name][band]
            line += f"{error / n / layout.total_kwp:6.0f} {100 * (watts - truth) / truth:+5.0f}%" if n else f"{'-':>13}"
        errors = day_errors[name]
        print(line + (f"{sum(errors) / len(errors):8.1f}%" if errors else ""))
    if total:
        print(f"P10-P90 band: {100 * inside / total:.0f} % of the hours inside, out of {total} (80 % is the aim)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a constant of analog.py")
    args = parser.parse_args()
    for pair in args.set:
        name, _, value = pair.partition("=")
        if not isinstance(getattr(analog, name, None), (int, float)) or not math.isfinite(float(value)):
            parser.error(f"{name} is not a constant of analog.py")
        setattr(analog, name, type(getattr(analog, name))(float(value)))
    replay(args.days)
