"""Map a config entry's data into the resolved model inputs.

Pure translation from the flat dict the config flow stores into the layout,
location and inverter cap the model consumes. Shares are normalised by kWp.
Kept separate from the flow + coordinator so the mapping is testable on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .solar.horizon import parse_horizon_profile
from .solar.irradiance import PanelOrientation
from .solar.power import PvLayout

INF = float("inf")

# Config entry keys.
CONF_LATITUDE = "latitude"
CONF_LONGITUDE = "longitude"
CONF_INVERTER_MAX_KW = "inverter_max_kw"
CONF_ARRAYS = "arrays"
# Learning loop.
CONF_PRODUCTION_ENTITY = "production_entity"
# Today-trend reference anchor (local hour at which the day's reference is frozen).
CONF_TREND_ANCHOR_HOUR = "trend_anchor_hour"
DEFAULT_TREND_ANCHOR_HOUR = 6
# Battery state-of-charge projection (optional). The whole feature is off until both the capacity and the
# live SoC entity are set; the rest carry sensible defaults. Consumption is not configured here: it is derived
# from the Home Assistant Energy dashboard.
CONF_BATTERY_CAPACITY_KWH = "battery_capacity_kwh"
CONF_BATTERY_SOC_ENTITY = "battery_soc_entity"
# Optional binary signal, on while the inverter is held back (zero export, grid limit): its hours are not learned.
CONF_CURTAILMENT_ENTITY = "curtailment_entity"
CONF_BATTERY_MAX_CHARGE_KW = "battery_max_charge_kw"
CONF_BATTERY_MAX_DISCHARGE_KW = "battery_max_discharge_kw"
CONF_BATTERY_MIN_SOC = "battery_min_soc"
CONF_BATTERY_EFFICIENCY = "battery_efficiency"
# The installation's own limits, and the battery values that move: a step of their own in the options, since most
# installations need none of them. A value read from an entity wins over the number typed for it.
CONF_EXPORT_LIMIT_KW = "export_limit_kw"
CONF_AC_LIMIT_KW = "ac_limit_kw"
CONF_BATTERY_MAX_SOC = "battery_max_soc"
CONF_BATTERY_CAPACITY_ENTITY = "battery_capacity_entity"
CONF_BATTERY_MIN_SOC_ENTITY = "battery_min_soc_entity"
CONF_BATTERY_MAX_SOC_ENTITY = "battery_max_soc_entity"
CONF_BATTERY_CHARGE_SCHEDULE = "battery_charge_schedule"
CONF_BATTERY_DISCHARGE_SCHEDULE = "battery_discharge_schedule"
# Opt-in accuracy benchmark, off by default. Switched on, the entry posts what it predicted, once an
# hour, to a collector that scores it against what the installation really produced. The payload and
# the reasons for it live in benchmark.py; nothing leaves the installation while this is off. One
# boolean and nothing else: it sits on the settings form with everything else, so there is no second
# form whose keys the first has to carry over, which is how the opt-in used to get dropped.
CONF_BENCHMARK_ENABLED = "benchmark_enabled"
DEFAULT_BATTERY_MIN_SOC = 10.0
DEFAULT_BATTERY_EFFICIENCY = 90.0
# Per-array keys.
CONF_TILT = "tilt"
CONF_AZIMUTH = "azimuth"
CONF_KWP = "kwp"
CONF_TRACKER = "tracker"
# Optional per-line horizon profile.
CONF_HORIZON_PROFILE = "horizon_profile"
# Optional per-line inverter cap (kW). For micro-inverter strings that saturate on their own: two very different
# orientations sharing one meter never peak together, so summing then clipping loses that per-string ceiling. When
# set, the line is clipped at this cap before the arrays are summed; the entry-level cap still bounds the total.
CONF_LINE_INVERTER_MAX_KW = "line_inverter_max_kw"
# This line and the one before it are a single string: they share its current, the weaker of the two.
CONF_IN_SERIES = "in_series_with_previous"

TRACKER_NONE = "none"
_VALID_TRACKERS = {"dual-axis", "single-axis-h", "single-axis-v"}

# Per-line geometry keys, split out of the flat form into one entry in the
# ``arrays`` list. An entry may hold several lines (e.g. two strings on one
# inverter): the model sums them by kWp share and the entry-level inverter cap
# applies to their combined output. Latitude/longitude here are an optional
# per-line override of the entry-level location (e.g. two roofs far enough
# apart to matter); unset, a line falls back to the entry's location.
LINE_KEYS: Tuple[str, ...] = (
    CONF_TILT,
    CONF_AZIMUTH,
    CONF_KWP,
    CONF_TRACKER,
    CONF_LINE_INVERTER_MAX_KW,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_HORIZON_PROFILE,
    CONF_IN_SERIES,
)
# The keys of the limits step (see BENCHMARK_KEYS for why each step owns its own).
LIMIT_KEYS: Tuple[str, ...] = (
    CONF_EXPORT_LIMIT_KW,
    CONF_AC_LIMIT_KW,
    CONF_BATTERY_MAX_SOC,
    CONF_BATTERY_CAPACITY_ENTITY,
    CONF_BATTERY_MIN_SOC_ENTITY,
    CONF_BATTERY_MAX_SOC_ENTITY,
    CONF_BATTERY_CHARGE_SCHEDULE,
    CONF_BATTERY_DISCHARGE_SCHEDULE,
)
# Where the weather comes from, when it is not the public service. Named so that diagnostics.py masks both.
CONF_WEATHER_URL = "weather_url"
CONF_WEATHER_API_KEY = "weather_api_key"
WEATHER_KEYS: Tuple[str, ...] = (CONF_WEATHER_URL, CONF_WEATHER_API_KEY)
# Entry-level settings, shared by every line in the entry.
SETTINGS_KEYS: Tuple[str, ...] = (
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_INVERTER_MAX_KW,
    CONF_PRODUCTION_ENTITY,
    CONF_TREND_ANCHOR_HOUR,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_SOC_ENTITY,
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_EFFICIENCY,
    CONF_CURTAILMENT_ENTITY,
    CONF_BENCHMARK_ENABLED,
    *LIMIT_KEYS,
    *WEATHER_KEYS,
)


# The settings edited on the benchmark step rather than the settings form. Each step rewrites only the
# keys its own form shows and carries the other's across, so saving one never silently clears the other.
BENCHMARK_KEYS: Tuple[str, ...] = (CONF_BENCHMARK_ENABLED,)


def split_line(user_input: Dict[str, Any]) -> Dict[str, Any]:
    """The per-line geometry fields of a submitted form (drops empty values)."""
    out = {k: user_input[k] for k in LINE_KEYS if user_input.get(k) is not None}
    if CONF_HORIZON_PROFILE in out:
        out[CONF_HORIZON_PROFILE] = parse_horizon_profile(out[CONF_HORIZON_PROFILE])
    return out


def split_settings(user_input: Dict[str, Any]) -> Dict[str, Any]:
    """The entry-level settings of a submitted form (drops empty values)."""
    return {k: user_input[k] for k in SETTINGS_KEYS if user_input.get(k) is not None}


def merge_entry_data(settings: Dict[str, Any], lines: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Assemble a config entry's data from entry-level settings + its panel lines."""
    return {**settings, CONF_ARRAYS: list(lines)}


def lines_from_config(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The panel lines stored in an entry, in order (empty when none)."""
    return list(data.get(CONF_ARRAYS) or [])


def _as_float(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f


def _kw_to_w_or_inf(value: Optional[float]) -> float:
    """A kW cap in watts, or INF when unset/non-positive (uncapped)."""
    return value * 1000.0 if (value is not None and value > 0) else INF


def layout_from_config(data: Dict[str, Any]) -> PvLayout:
    """Resolve the configured arrays into orientations + kWp-normalised shares."""
    arrays = data.get(CONF_ARRAYS) or []
    orientations: List[PanelOrientation] = []
    coords: List[Optional[Tuple[float, float]]] = []
    kwps: List[float] = []
    caps: List[float] = []

    for arr in arrays:
        tilt = _as_float(arr.get(CONF_TILT)) or 0.0
        azimuth = _as_float(arr.get(CONF_AZIMUTH)) or 0.0
        # "none" (and anything not a known tracker) is a fixed array.
        raw_tracker = arr.get(CONF_TRACKER)
        tracker = raw_tracker if raw_tracker in _VALID_TRACKERS else None
        horizon = parse_horizon_profile(arr.get(CONF_HORIZON_PROFILE))
        orientations.append(
            PanelOrientation(
                tilt_deg=tilt,
                azimuth_deg=azimuth,
                tracker=tracker,
                horizon_profile=horizon,
            )
        )

        kwp = _as_float(arr.get(CONF_KWP))
        kwps.append(max(0.0, kwp) if kwp is not None else 0.0)

        lat = _as_float(arr.get(CONF_LATITUDE))
        lon = _as_float(arr.get(CONF_LONGITUDE))
        coords.append((lat, lon) if (lat is not None and lon is not None) else None)

        cap_kw = _as_float(arr.get(CONF_LINE_INVERTER_MAX_KW))
        caps.append(_kw_to_w_or_inf(cap_kw))

    total_kwp = sum(kwps)
    if total_kwp > 0:
        shares = [k / total_kwp for k in kwps]
    else:
        # No usable kWp: equal split keeps the arrays in lockstep; total_kwp 0
        # zeroes every watt figure, so the forecast is flat until a peak power is set.
        shares = [1.0 / len(kwps) for _ in kwps] if kwps else []

    # Empty caps list when no line carries one: the model then clips only the combined total.
    line_caps = caps if any(c != INF for c in caps) else []
    in_series = [i > 0 and bool(arr.get(CONF_IN_SERIES)) for i, arr in enumerate(arrays)]
    return PvLayout(
        orientations=orientations,
        shares=shares,
        coords=coords,
        total_kwp=total_kwp,
        caps=line_caps,
        in_series=in_series if any(in_series) else [],
    )


def location_from_config(
    data: Dict[str, Any],
    home_lat: float,
    home_lon: float,
) -> Tuple[float, float]:
    """The configured location, or the Home Assistant home when not overridden."""
    lat = _as_float(data.get(CONF_LATITUDE))
    lon = _as_float(data.get(CONF_LONGITUDE))
    if lat is not None and lon is not None:
        return lat, lon
    return home_lat, home_lon


def inverter_max_w_from_config(data: Dict[str, Any]) -> float:
    """Inverter clip in watts, INF when unset."""
    kw = _as_float(data.get(CONF_INVERTER_MAX_KW))
    return _kw_to_w_or_inf(kw)


def learning_from_config(data: Dict[str, Any]) -> Optional[str]:
    """The PV production entity that drives the learned correction, or None.

    The learning reads this entity's real production; without it the forecast stays
    uncorrected. Hours the inverter was held back are left out (see curtailment.py).
    """
    return data.get(CONF_PRODUCTION_ENTITY) or None


def curtailment_entity_from_config(data: Dict[str, Any]) -> Optional[str]:
    """The optional curtailment signal entity, or None."""
    return data.get(CONF_CURTAILMENT_ENTITY) or None


def benchmark_enabled_from_config(data: Dict[str, Any]) -> bool:
    """Whether this entry takes part in the public accuracy benchmark. Off unless explicitly on."""
    return bool(data.get(CONF_BENCHMARK_ENABLED))


def trend_anchor_hour_from_config(data: Dict[str, Any]) -> int:
    """Local hour (0-23) at which today's trend reference is frozen, default 06:00."""
    h = _as_float(data.get(CONF_TREND_ANCHOR_HOUR))
    if h is None:
        return DEFAULT_TREND_ANCHOR_HOUR
    return int(max(0, min(23, h)))


@dataclass(frozen=True)
class GridLimits:
    """What the installation may deliver, in watts, INF where nothing holds it."""

    export_w: float = INF  # what the grid accepts, 0 for a zero-export rule
    ac_w: float = INF  # what the inverter passes on to the house and the grid, the battery left aside


@dataclass(frozen=True)
class BatteryConfig:
    """Resolved battery inputs for the SoC projection. Powers are in watts (INF when uncapped), the SoC
    bounds are fractions 0..1, and efficiency is the round-trip fraction applied on the charging side."""

    capacity_kwh: float
    soc_entity: str
    max_charge_w: float
    max_discharge_w: float
    min_soc_frac: float
    efficiency: float
    max_soc_frac: float = 1.0


def battery_from_config(data: Dict[str, Any]) -> Optional[BatteryConfig]:
    """Resolve the battery config, or None when the feature is off.

    The projection needs a usable capacity and a live SoC entity to start from; without either the whole
    feature stays off. The remaining fields fall back to sensible defaults (10% reserve, 90% round-trip).
    """
    capacity = _as_float(data.get(CONF_BATTERY_CAPACITY_KWH))
    soc_entity = data.get(CONF_BATTERY_SOC_ENTITY) or None
    if capacity is None or capacity <= 0 or not soc_entity:
        return None

    max_charge_kw = _as_float(data.get(CONF_BATTERY_MAX_CHARGE_KW))
    max_discharge_kw = _as_float(data.get(CONF_BATTERY_MAX_DISCHARGE_KW))
    min_soc = _as_float(data.get(CONF_BATTERY_MIN_SOC))
    max_soc = _as_float(data.get(CONF_BATTERY_MAX_SOC))
    efficiency = _as_float(data.get(CONF_BATTERY_EFFICIENCY))

    if min_soc is None:
        min_soc = DEFAULT_BATTERY_MIN_SOC
    if efficiency is None:
        efficiency = DEFAULT_BATTERY_EFFICIENCY

    return BatteryConfig(
        capacity_kwh=capacity,
        soc_entity=soc_entity,
        max_charge_w=_kw_to_w_or_inf(max_charge_kw),
        max_discharge_w=_kw_to_w_or_inf(max_discharge_kw),
        min_soc_frac=max(0.0, min(1.0, min_soc / 100.0)),
        efficiency=max(0.1, min(1.0, efficiency / 100.0)),
        max_soc_frac=max(0.0, min(1.0, max_soc / 100.0)) if max_soc else 1.0,
    )


def battery_expected(data: Dict[str, Any]) -> bool:
    """Whether the entry describes a battery, even one whose capacity is only known once its entity answers."""
    return bool(data.get(CONF_BATTERY_SOC_ENTITY)) and (
        bool(data.get(CONF_BATTERY_CAPACITY_ENTITY)) or battery_from_config(data) is not None
    )


# Where each battery value may be read from instead of typed: (entity key, number key).
BATTERY_ENTITIES: Tuple[Tuple[str, str], ...] = (
    (CONF_BATTERY_CAPACITY_ENTITY, CONF_BATTERY_CAPACITY_KWH),
    (CONF_BATTERY_MIN_SOC_ENTITY, CONF_BATTERY_MIN_SOC),
    (CONF_BATTERY_MAX_SOC_ENTITY, CONF_BATTERY_MAX_SOC),
)


def grid_limits_from_config(data: Dict[str, Any]) -> Optional[GridLimits]:
    """The export and AC limits, or None when neither is set. An export limit of 0 is a limit, not a blank."""
    export = _as_float(data.get(CONF_EXPORT_LIMIT_KW))
    ac = _as_float(data.get(CONF_AC_LIMIT_KW))
    if export is None and not ac:
        return None
    return GridLimits(export_w=INF if export is None else max(0.0, export) * 1000.0, ac_w=_kw_to_w_or_inf(ac))
