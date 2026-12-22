"""Open-Meteo client.

Thin transport over ``/v1/forecast``. Hourly cloud layers
(``cloud_cover_low/mid/high``, fused into one weighted cover),
``shortwave_radiation_instant``, ``direct_radiation_instant``,
``diffuse_radiation_instant``, ``temperature_2m``, ``wind_speed_10m``,
``snow_depth``, ``snowfall``. Values are the per-hour median across
``pick_models_for_location`` (a regional high-resolution model paired with a
global one). A second, best-effort call over a
wider model ensemble adds only the cross-model cloud spread, a
forecast-uncertainty signal.

No unit parameters are sent, so Open-Meteo returns its defaults (W/m2 for
irradiance, degC, snow depth in metres, snowfall in centimetres). URL construction and parsing are pure
functions, testable without a network or aiohttp; the async fetchers take a
caller-provided session (HA's shared aiohttp client).
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, List, Optional, TypeVar

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from aiohttp import ClientSession

try:
    from aiohttp import ContentTypeError
except ImportError:  # aiohttp is not installed in the pure-python test env; only used for isinstance checks

    class ContentTypeError(Exception):  # type: ignore[no-redef]
        pass


_BASE_URL = "https://api.open-meteo.com/v1/forecast"

_T = TypeVar("_T")

# Open-Meteo occasionally answers a valid request with a non-200 or an empty payload (a brief
# rate-limit or hiccup). A couple of retries turn that transient blank into a success instead of a
# failed refresh. The waits are wide enough to outlast a short overload and drawn at random, so that
# the installations refused together do not come back together.
_RETRY_ATTEMPTS = 3
_RETRY_DELAYS_S = ((6.0, 12.0), (16.0, 24.0))
# Per-request timeout. Without it a stalled connection could hang a refresh indefinitely and leave a
# config entry's sensors unavailable until a manual update_entity; a timeout instead becomes a None
# result that the retry + last-good-reuse path recovers from.
_REQUEST_TIMEOUT_S = 30
# The full history is a much heavier answer, 40 to 50 seconds on some regional models. It is asked for
# once, so it is worth waiting for: cut short, it would fail and be asked for again. Tried twice rather
# than three times, because a first setup waits on it.
_HISTORY_TIMEOUT_S = 60
_HISTORY_ATTEMPTS = 2
_HISTORY_DAYS = 14

WEATHER_HOURLY = (
    "cloud_cover_low,cloud_cover_mid,cloud_cover_high,"
    "shortwave_radiation_instant,direct_radiation_instant,diffuse_radiation_instant,"
    "temperature_2m,wind_speed_10m,snow_depth,snowfall"
)
# The ensemble spread call needs only the aggregate cover to measure model disagreement.
WEATHER_SPREAD_HOURLY = "cloud_cover"

# Wider ensemble, used only for the cross-model cloud spread (a forecast-uncertainty signal). The
# weather VALUES come from pick_models_for_location; this call runs alongside and we read the per-hour
# disagreement across these models. Open-Meteo suffixes each variable key with the model name. A broad,
# global-ish set: models that do not cover the location return nulls and drop out of the spread.
WEATHER_MODELS = (
    "ecmwf_ifs025",
    "gfs_seamless",
    "icon_seamless",
    "gem_seamless",
    "meteofrance_seamless",
)


# Regional high-resolution model (paired with a global one for the median) and its coverage box, per
# area: (model, lat_min, lat_max, lon_min, lon_max).
_REGIONAL_MODELS: tuple[tuple[str, float, float, float, float], ...] = (
    ("meteofrance_seamless", 41.3, 51.2, -5.5, 8.5),  # France + Corsica (AROME 1.3 km)
    ("ukmo_seamless", 49.5, 61.0, -10.5, 2.0),  # UK & Ireland (UKMO 2 km)
    ("dwd_icon_seamless", 46.0, 56.0, 5.0, 22.0),  # Central Europe (ICON-D2 2 km)
    ("italia_meteo_arpae_icon_2i", 36.5, 47.0, 10.0, 18.5),  # Italy
    ("metno_seamless", 54.5, 71.5, 4.0, 32.0),  # Nordics (MET Nordic 1 km)
    ("gfs_seamless", 24.5, 49.5, -125.0, -66.5),  # CONUS (HRRR via gfs_seamless)
    ("kma_seamless", 33.0, 38.7, 125.0, 129.7),  # Korea (box enclosed by Japan), Jeju to the DMZ
    ("jma_seamless", 24.0, 46.0, 122.0, 146.0),  # Japan (JMA MSM 5 km)
    ("bom_access_global", -47.5, -10.0, 112.0, 179.0),  # Australia & NZ (BOM ACCESS-G)
)


def _encloses(outer: tuple, inner: tuple) -> bool:
    """Whether `outer`'s box wholly contains `inner`'s, the two being different boxes."""
    _, o_lat_min, o_lat_max, o_lon_min, o_lon_max = outer
    _, i_lat_min, i_lat_max, i_lon_min, i_lon_max = inner
    return outer is not inner and (
        o_lat_min <= i_lat_min and i_lat_max <= o_lat_max and o_lon_min <= i_lon_min and i_lon_max <= o_lon_max
    )


# The coverage boxes overlap: national borders are fuzzy, so eastern France also falls in the
# Central-Europe box and southern England in the France box, while Korea's box sits entirely inside
# Japan's. Two rules, in order. A box that wholly contains another candidate is dropped, because the
# narrower one is the more specific answer wherever both apply. Among what is left, keep the box the
# point sits most centrally inside, as a fraction of that box's own size, which settles a border
# overlap without depending on declaration order. Centrality alone could not do the enclosed case:
# near the small box's own edge the vast box around it scores higher, and Jeju, on the southern edge
# of the Korea box, was forecast from the Japanese model. Anywhere uncovered falls back to two
# independent global models, whose median beats either alone.
def pick_models_for_location(lat: float, lon: float) -> list[str]:
    """Model set for the weather request: the most central regional model plus a global one, or two globals."""
    GLOBAL = "ecmwf_ifs025"
    inside = [box for box in _REGIONAL_MODELS if box[1] <= lat <= box[2] and box[3] <= lon <= box[4]]
    candidates = [box for box in inside if not any(_encloses(box, other) for other in inside)]
    best: str | None = None
    best_score = float("-inf")
    for model, lat_min, lat_max, lon_min, lon_max in candidates:
        # Distance to the nearest edge as a fraction of the box's extent (0 on an edge, 0.5 dead centre).
        score = min(
            (lat - lat_min) / (lat_max - lat_min),
            (lat_max - lat) / (lat_max - lat_min),
            (lon - lon_min) / (lon_max - lon_min),
            (lon_max - lon) / (lon_max - lon_min),
        )
        if score > best_score:
            best_score = score
            best = model
    if best is not None:
        return [best, GLOBAL]
    return [GLOBAL, "gfs_seamless"]  # elsewhere: two globals


@dataclass(frozen=True)
class WeatherSeries:
    """Parallel hourly arrays, times are UTC-aware datetimes. Values are the
    per-hour median across pick_models_for_location."""

    times: list[datetime]
    cloud: list[float | None]  # weighted cover % (low + 0.6*mid + 0.2*high), 0 where a layer was missing
    shortwave: list[float]  # GHI, W/m2 (instant)
    direct: list[float]  # W/m2 on the horizontal
    diffuse: list[float]  # W/m2 on the horizontal
    temp: list[float]  # degC
    wind: list[float]  # Open-Meteo default (km/h)
    snow: list[float]  # snow depth on the ground, metres
    # Per-hour standard deviation of cloud cover across the ensemble models (model disagreement),
    # overlaid from the best-effort ensemble call. Empty when that call yielded nothing. Read as a
    # forecast-uncertainty signal by the reliability index.
    # None where the ensemble said nothing about an hour, never 0.0: a missing answer is not the
    # models agreeing perfectly, and the reliability index reads this as agreement.
    cloud_spread: list[Optional[float]] = field(default_factory=list)
    # Snow fallen during the hour that ends at each time, centimetres. It decides what is on the panels
    # (solar/snow.py); the depth above only says what is on the ground.
    snowfall: list[Optional[float]] = field(default_factory=list)


def build_weather_url(
    lat: float, lon: float, *, past_days: int = 0, forecast_days: int = 7, ensemble: bool = False
) -> str:
    """URL for the weather (forecast inputs) request.

    Default (``ensemble=False``) fetches the full variable set over ``pick_models_for_location``
    (median-fused). ``ensemble=True`` fetches only the aggregate cover over the
    wider model set, used to derive the cross-model cloud spread.
    """
    if ensemble:
        models = ",".join(WEATHER_MODELS)
        hourly = WEATHER_SPREAD_HOURLY
    else:
        models = ",".join(pick_models_for_location(lat, lon))
        hourly = WEATHER_HOURLY
    return (
        f"{_BASE_URL}"
        f"?latitude={lat:.4f}"
        f"&longitude={lon:.4f}"
        f"&hourly={hourly}"
        f"&models={models}"
        f"&past_days={past_days}&forecast_days={forecast_days}&timezone=UTC"
    )


def parse_times(time_strs: list[str]) -> list[datetime]:
    """Open-Meteo ``timezone=UTC`` stamps ('YYYY-MM-DDTHH:MM') to UTC datetimes.

    The stamps carry no offset and are wall-clock UTC, hence the explicit tzinfo.
    """
    return [datetime.fromisoformat(s).replace(tzinfo=timezone.utc) for s in time_strs]


def _model_arrays(hourly: dict[str, Any], base: str) -> List[list]:
    """Every per-model array for ``base``: the bare key (single-model response) and any
    ``base_<model>`` variants (multi-model response)."""
    out: List[list] = []
    prefix = base + "_"
    for key, val in hourly.items():
        if (key == base or key.startswith(prefix)) and isinstance(val, list):
            out.append(val)
    return out


def _finite_at(arrays: List[list], i: int) -> List[float]:
    vals: List[float] = []
    for a in arrays:
        if i < len(a):
            v = a[i]
            if isinstance(v, (int, float)) and math.isfinite(v):
                vals.append(float(v))
    return vals


def _median(vals: List[float]) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    m = n // 2
    return s[m] if n % 2 else (s[m - 1] + s[m]) / 2.0


def _stdev(vals: List[float]) -> Optional[float]:
    if len(vals) < 2:
        return None
    mean = sum(vals) / len(vals)
    return (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5


def _clamp_pct(v: Optional[float]) -> float:
    """A cloud-layer percentage clamped to [0, 100]; missing / non-finite reads as 0 (clear)."""
    if v is None or not math.isfinite(v):
        return 0.0
    return max(0.0, min(100.0, v))


def cloud_effective(low: Optional[float], mid: Optional[float], high: Optional[float]) -> float:
    """One weighted cover from the three layers: low cloud attenuates far more than high cirrus. Each layer is clamped to [0, 100] first; missing layers count as clear."""
    return min(100.0, _clamp_pct(low) + 0.6 * _clamp_pct(mid) + 0.2 * _clamp_pct(high))


def parse_weather(payload: dict[str, Any]) -> WeatherSeries | None:
    """Build a WeatherSeries from an Open-Meteo payload, fusing the picker models to the per-hour
    median and the three cloud layers into one weighted cover. Returns None when there are no
    timestamps or no cloud layers. Works for a single-model response too (median of one = the value)."""
    hourly = payload.get("hourly") or {}
    time_strs = hourly.get("time") or []
    low_arrays = _model_arrays(hourly, "cloud_cover_low")
    if not time_strs or not any(low_arrays):
        return None
    n = len(time_strs)

    def fuse(base: str) -> list:
        arrays = _model_arrays(hourly, base)
        return [_median(_finite_at(arrays, i)) for i in range(n)]

    # Median each layer across models first, then combine into the weighted cover.
    # cloud_effective always returns a float, but the field is list[float | None] like the fused layers.
    low, mid, high = fuse("cloud_cover_low"), fuse("cloud_cover_mid"), fuse("cloud_cover_high")
    cloud: list[float | None] = [cloud_effective(low[i], mid[i], high[i]) for i in range(n)]

    return WeatherSeries(
        times=parse_times(time_strs),
        cloud=cloud,
        shortwave=fuse("shortwave_radiation_instant"),
        direct=fuse("direct_radiation_instant"),
        diffuse=fuse("diffuse_radiation_instant"),
        temp=fuse("temperature_2m"),
        wind=fuse("wind_speed_10m"),
        snow=fuse("snow_depth"),
        snowfall=fuse("snowfall"),
        # Baseline zero spread aligned to times; the ensemble call overlays the real cross-model spread.
        cloud_spread=[None] * n,
    )


def parse_cloud_spread(payload: dict[str, Any]) -> tuple[list[datetime], list[float]] | None:
    """(times, per-hour cloud spread) from an ENSEMBLE payload, or None when unusable.

    The spread is the standard deviation of cloud cover across the models at each hour. Returned
    with its own times so it can be overlaid onto the values series by timestamp, even if the
    two responses ever cover slightly different hours.
    """
    hourly = payload.get("hourly") or {}
    time_strs = hourly.get("time") or []
    # "cloud_cover" is a string-prefix of the per-layer keys ("cloud_cover_low" and friends), so
    # _model_arrays' prefix match would fold them into this aggregate lookup if a payload ever
    # carried both key families at once. Today the values and ensemble calls are two separate HTTP
    # responses, so this never happens. An assert would not help: the only caller catches every
    # exception, so it would read as "no spread this refresh", which downstream reads as the models
    # agreeing perfectly. Refuse the payload and say why.
    if any(k.startswith(("cloud_cover_low", "cloud_cover_mid", "cloud_cover_high")) for k in hourly):
        _LOGGER.warning(
            "Ensemble response carries per-layer cloud keys as well as the aggregate; "
            "the cross-model spread is skipped this refresh rather than read from the wrong arrays"
        )
        return None
    cloud_arrays = _model_arrays(hourly, "cloud_cover")
    if not time_strs or not any(cloud_arrays):
        return None
    spread = [_stdev(_finite_at(cloud_arrays, i)) or 0.0 for i in range(len(time_strs))]
    return parse_times(time_strs), spread


def _overlay_cloud_spread(
    series: WeatherSeries, spread_times: list[datetime], spread_vals: list[float]
) -> WeatherSeries:
    """Return ``series`` with the ensemble cloud spread aligned onto its own hours, None where absent.

    The ensemble call is best effort and its window does not always match; an hour it did not cover
    has no spread, which is not the same as a spread of zero. Filled with zero it reads downstream as
    every model agreeing exactly, and the published reliability rises on a call that failed.
    """
    by_time = dict(zip(spread_times, spread_vals))
    return replace(series, cloud_spread=[by_time.get(t) for t in series.times])


_SERIES_FIELDS = ("cloud", "shortwave", "direct", "diffuse", "temp", "wind", "snow", "cloud_spread", "snowfall")


def merge_weather(held: WeatherSeries | None, fresh: WeatherSeries, start: datetime) -> WeatherSeries:
    """``fresh``, completed with the hours of ``held`` that come before it, from ``start`` on.

    The fresh answer wins for every hour it carries, including one it leaves blank: what was held there
    may be a forecast made before the hour happened. Returned as it is when it already reaches ``start``.
    """
    first = fresh.times[0]
    if held is None or first <= start:
        return fresh
    keep = [i for i, t in enumerate(held.times) if start <= t < first]
    return WeatherSeries(
        times=[held.times[i] for i in keep] + fresh.times,
        **{name: [getattr(held, name)[i] for i in keep] + getattr(fresh, name) for name in _SERIES_FIELDS},
    )


def is_continuous(series: WeatherSeries) -> bool:
    """Whether the hours follow each other without a hole and every field has one value per hour."""
    hour = timedelta(hours=1)
    return (
        bool(series.times)
        and all(b - a == hour for a, b in zip(series.times, series.times[1:]))
        and all(len(getattr(series, name)) == len(series.times) for name in _SERIES_FIELDS)
    )


def series_to_dict(series: WeatherSeries) -> dict[str, Any]:
    """A continuous series as plain JSON: its first hour and the columns."""
    return {
        "start": series.times[0].isoformat(),
        **{name: getattr(series, name) for name in _SERIES_FIELDS},
    }


def series_from_dict(data: dict[str, Any]) -> WeatherSeries | None:
    """The series written by ``series_to_dict``, or None when the content is not one."""
    try:
        start = datetime.fromisoformat(data["start"])
        if start.tzinfo is None:
            return None
        columns = {name: list(data[name]) for name in _SERIES_FIELDS}
        times = [start + timedelta(hours=i) for i in range(len(columns["cloud"]))]
        series = WeatherSeries(times=times, **columns)
    except (KeyError, TypeError, ValueError):
        return None
    return series if is_continuous(series) else None


async def _get_json(session: ClientSession, url: str, timeout_s: Optional[float] = None) -> Optional[dict]:
    """GET ``url`` as JSON once. None on a non-200, a timeout, or a malformed/non-JSON 200 body, so
    the caller's retry + last-good-reuse path recovers instead of a stalled or garbled response
    hanging or failing the whole refresh. Other transport errors propagate and become an
    UpdateFailed, retried on the next cycle."""
    try:
        async with asyncio.timeout(_REQUEST_TIMEOUT_S if timeout_s is None else timeout_s):
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                try:
                    return await resp.json()
                except (ContentTypeError, ValueError):
                    return None
    except TimeoutError:
        return None


async def _fetch_parsed(
    session: ClientSession,
    url: str,
    parser: Callable[[dict[str, Any]], Optional[_T]],
    timeout_s: Optional[float] = None,
    attempts: Optional[int] = None,
) -> Optional[_T]:
    """GET ``url`` and run ``parser``, retrying an empty/non-200 response. None once exhausted."""
    attempts = _RETRY_ATTEMPTS if attempts is None else attempts
    for attempt in range(attempts):
        payload = await _get_json(session, url, timeout_s)
        result = parser(payload) if payload is not None else None
        if result is not None:
            return result
        if attempt + 1 < attempts:
            await asyncio.sleep(random.uniform(*_RETRY_DELAYS_S[attempt]))
    return None


async def _ensemble_spread(
    session: ClientSession, url: str, timeout_s: Optional[float] = None, attempts: Optional[int] = None
) -> Optional[tuple[list[datetime], list[float]]]:
    """Best-effort ensemble fetch: any failure, whether a bad response exhausting its retries or a
    raised transport error, reads as 'no spread this refresh' instead of failing the whole call."""
    try:
        return await _fetch_parsed(session, url, parse_cloud_spread, timeout_s, attempts)
    except Exception:
        return None


async def fetch_weather(
    session: ClientSession,
    lat: float,
    lon: float,
    *,
    past_days: int = 0,
    forecast_days: int = 7,
) -> WeatherSeries | None:
    """GET the weather inputs. The picker-median call carries the values (required); a second,
    best-effort ensemble call adds only the cross-model cloud spread. The two hit independent
    Open-Meteo endpoints and are fetched concurrently, so a slow or retried values call does not also
    serialize the ensemble call's own latency on top of it. If the ensemble call fails, the values
    series is returned with a zero spread rather than failing the whole refresh."""
    base_url = build_weather_url(lat, lon, past_days=past_days, forecast_days=forecast_days)
    ensemble_url = build_weather_url(lat, lon, past_days=past_days, forecast_days=forecast_days, ensemble=True)
    heavy = past_days > _HISTORY_DAYS
    timeout_s = _HISTORY_TIMEOUT_S if heavy else _REQUEST_TIMEOUT_S
    attempts = _HISTORY_ATTEMPTS if heavy else _RETRY_ATTEMPTS
    # return_exceptions so a raised values call does not leave the ensemble call running with nobody
    # holding it: gather cancels nothing on the first failure, and that task is created here rather
    # than by the config entry, so unloading the entry would not reach it either.
    series, spread = await asyncio.gather(
        _fetch_parsed(session, base_url, parse_weather, timeout_s, attempts),
        _ensemble_spread(session, ensemble_url, timeout_s, attempts),
        return_exceptions=True,
    )
    # Both are settled by now, so nothing is left running. The values call's failure is still the
    # caller's to handle, and becomes the retry it was before; the ensemble call's is not.
    if isinstance(series, BaseException):
        raise series
    if series is None:
        return None
    if isinstance(spread, BaseException) or spread is None:
        return series
    return _overlay_cloud_spread(series, spread[0], spread[1])
