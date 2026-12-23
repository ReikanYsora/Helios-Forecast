"""Config + options flow.

One config entry describes a photovoltaic installation feeding a single production
sensor. It holds one or more panel lines (each a group of co-oriented panels); the
model sums the lines by kWp share and the entry-level inverter cap applies to their
combined output. This is what lets two strings on one inverter (only a combined
production sensor available) share a single entry: add a line per orientation.

Adding the integration walks the first line + the entry-level settings, then loops
"add another line?" for as many lines as needed. The options flow (Configure button)
edits the settings and the lines in place, so history is kept.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .config import (
    BENCHMARK_KEYS,
    CONF_AC_LIMIT_KW,
    CONF_AZIMUTH,
    CONF_BATTERY_CAPACITY_ENTITY,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_CHARGE_SCHEDULE,
    CONF_BATTERY_DISCHARGE_SCHEDULE,
    CONF_BATTERY_EFFICIENCY,
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_MAX_SOC,
    CONF_BATTERY_MAX_SOC_ENTITY,
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_MIN_SOC_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_BENCHMARK_ENABLED,
    CONF_CURTAILMENT_ENTITY,
    CONF_EXPORT_LIMIT_KW,
    CONF_HORIZON_PROFILE,
    CONF_IN_SERIES,
    CONF_INVERTER_MAX_KW,
    CONF_KWP,
    CONF_LATITUDE,
    CONF_LINE_INVERTER_MAX_KW,
    CONF_LONGITUDE,
    CONF_PRODUCTION_ENTITY,
    CONF_TILT,
    CONF_TRACKER,
    CONF_TREND_ANCHOR_HOUR,
    CONF_WEATHER_API_KEY,
    CONF_WEATHER_URL,
    DEFAULT_BATTERY_EFFICIENCY,
    DEFAULT_BATTERY_MIN_SOC,
    DEFAULT_TREND_ANCHOR_HOUR,
    LIMIT_KEYS,
    TRACKER_NONE,
    WEATHER_KEYS,
    lines_from_config,
    location_from_config,
    merge_entry_data,
    split_line,
    split_settings,
)
from .const import DOMAIN
from .openmeteo import WeatherSource, source_answers, weather_source

_DEFAULT_NAME = "Helios Forecast"
_NAME = "name"
# Control keys, read for flow branching and never stored (split_line / split_settings
# only keep the geometry / settings keys).
_ADD_ANOTHER = "add_another"
_REMOVE = "remove_this_line"

_BOX = selector.NumberSelectorMode.BOX
# Energy sensors only: the learning reads hourly "sum" statistics (change in kWh), which a
# power (W) sensor lacks; picking one would silently disable the learning and cap the
# reliability index (a power sensor only records a mean).
_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="energy"))
_BOOL = selector.BooleanSelector()
# The curtailment signal: anything that reads on/off.
_CURTAIL_ENTITY = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean", "switch"])
)
_HOUR = selector.NumberSelector(selector.NumberSelectorConfig(min=0, max=23, step=1, mode=_BOX))
# Numeric geometry / power fields as explicit NumberSelectors: a proper numeric input
# with a defined decimal step, so decimals (e.g. 2.61 kWp) are entered and stored as
# real floats instead of being misparsed by the browser locale.
_TILT = selector.NumberSelector(
    selector.NumberSelectorConfig(min=0, max=90, step=1, mode=_BOX, unit_of_measurement="°")
)
_AZIMUTH = selector.NumberSelector(
    selector.NumberSelectorConfig(min=0, max=360, step=1, mode=_BOX, unit_of_measurement="°")
)
_KWP = selector.NumberSelector(selector.NumberSelectorConfig(min=0, step=0.01, mode=_BOX, unit_of_measurement="kWp"))
_INVERTER = selector.NumberSelector(selector.NumberSelectorConfig(min=0, step=0.1, mode=_BOX, unit_of_measurement="kW"))
# step "any": user input is not rounded to it (HA only uses it for the slider / keyboard step), so
# coordinates keep whatever precision is typed instead of being rounded to a fixed decimal count.
_LATITUDE = selector.NumberSelector(selector.NumberSelectorConfig(min=-90, max=90, step="any", mode=_BOX))
_LONGITUDE = selector.NumberSelector(selector.NumberSelectorConfig(min=-180, max=180, step="any", mode=_BOX))
_TRACKER = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=[TRACKER_NONE, "dual-axis", "single-axis-h", "single-axis-v"],
        translation_key="tracker",
        mode=selector.SelectSelectorMode.DROPDOWN,
    )
)
# Manual horizon obstacle elevation profile (comma-separated angles or list).
_HORIZON = selector.TextSelector(selector.TextSelectorConfig(multiline=False))
_TEXT = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.URL))
_SECRET = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))
# Battery SoC projection fields. Capacity in kWh, the live SoC entity (a % battery sensor), and the optional
# limits / efficiency as percentages. Charge / discharge power reuse the kW input.
_KWH = selector.NumberSelector(selector.NumberSelectorConfig(min=0, step=0.1, mode=_BOX, unit_of_measurement="kWh"))
_SOC_ENTITY = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="battery"))
_PERCENT = selector.NumberSelector(
    selector.NumberSelectorConfig(min=0, max=100, step=1, mode=_BOX, unit_of_measurement="%")
)


# A battery value an entity gives: a sensor of the battery, or a helper the owner turns by hand.
_VALUE_ENTITY = selector.EntitySelector(selector.EntitySelectorConfig(domain=["sensor", "number", "input_number"]))
_SCHEDULE = selector.EntitySelector(selector.EntitySelectorConfig(domain="schedule"))


def _optional(fields: dict[Any, Any], key: str, sel: Any, suggested_value: Any) -> None:
    """Add one optional field to ``fields``, pre-filled with ``suggested_value`` when given."""
    fields[vol.Optional(key, description={"suggested_value": suggested_value})] = sel


def _line_fields(
    arr: dict[str, Any] | None,
    home_lat: float,
    home_lon: float,
    *,
    with_add_another: bool,
    add_another_default: bool = False,
    allow_remove: bool = False,
    follows_another: bool = False,
) -> dict[Any, Any]:
    """One panel line's geometry fields, pre-filled from ``arr`` when editing.

    ``with_add_another`` appends the "add another line" toggle; ``allow_remove`` (options
    flow, when the entry has more than one line) appends a "remove this line" toggle;
    ``follows_another`` offers to wire this line in series with the one before it.
    """
    arr = arr or {}
    fields: dict[Any, Any] = {
        vol.Required(CONF_TILT, default=arr.get(CONF_TILT, 30)): _TILT,
        vol.Required(CONF_AZIMUTH, default=arr.get(CONF_AZIMUTH, 180)): _AZIMUTH,
    }
    # kWp has no static default (it must be typed on add); on edit we seed it with the
    # current value so the field comes up filled.
    kwp_key = vol.Required(CONF_KWP, default=arr[CONF_KWP]) if CONF_KWP in arr else vol.Required(CONF_KWP)
    fields[kwp_key] = _KWP
    # Optional per-line inverter cap: a micro-inverter string that saturates on its own, distinct from the
    # entry-level cap that bounds the combined total. Left empty, the line is uncapped.
    _optional(fields, CONF_LINE_INVERTER_MAX_KW, _INVERTER, arr.get(CONF_LINE_INVERTER_MAX_KW))
    fields[vol.Required(CONF_TRACKER, default=arr.get(CONF_TRACKER, TRACKER_NONE))] = _TRACKER
    # Optional per-line location override, for a line far enough from the entry's home coordinates
    # (e.g. a detached outbuilding) that it needs its own sun geometry. Pre-filled with the entry's
    # home coordinates so the field never comes up blank, which does mean an untouched form hands
    # them straight back and the line then carries its own copy of the home position.
    _optional(fields, CONF_LATITUDE, _LATITUDE, arr.get(CONF_LATITUDE, home_lat))
    _optional(fields, CONF_LONGITUDE, _LONGITUDE, arr.get(CONF_LONGITUDE, home_lon))
    existing_horizon = arr.get(CONF_HORIZON_PROFILE)
    horizon_str = (
        ", ".join(str(round(v, 1)) for v in existing_horizon)
        if isinstance(existing_horizon, list) and any(existing_horizon)
        else existing_horizon
    )
    _optional(fields, CONF_HORIZON_PROFILE, _HORIZON, horizon_str)
    if follows_another:
        fields[vol.Optional(CONF_IN_SERIES, default=bool(arr.get(CONF_IN_SERIES)))] = _BOOL
    if allow_remove:
        fields[vol.Optional(_REMOVE, default=False)] = _BOOL
    if with_add_another:
        fields[vol.Optional(_ADD_ANOTHER, default=add_another_default)] = _BOOL
    return fields


def _settings_fields(
    home_lat: float,
    home_lon: float,
    *,
    settings: dict[str, Any] | None = None,
) -> dict[Any, Any]:
    """Entry-level settings: location, inverter cap, production sensor, trend anchor.

    Location defaults to the Home Assistant home; the rest are optional. The entry name is
    collected separately in the config flow (it becomes the title) and edited through Home
    Assistant's own rename action, so it is not part of these fields.
    """
    s = settings or {}
    fields: dict[Any, Any] = {}
    _optional(fields, CONF_LATITUDE, _LATITUDE, s.get(CONF_LATITUDE, home_lat))
    _optional(fields, CONF_LONGITUDE, _LONGITUDE, s.get(CONF_LONGITUDE, home_lon))
    _optional(fields, CONF_INVERTER_MAX_KW, _INVERTER, s.get(CONF_INVERTER_MAX_KW))
    _optional(fields, CONF_PRODUCTION_ENTITY, _SENSOR, s.get(CONF_PRODUCTION_ENTITY))
    fields[vol.Optional(CONF_TREND_ANCHOR_HOUR, default=s.get(CONF_TREND_ANCHOR_HOUR, DEFAULT_TREND_ANCHOR_HOUR))] = (
        _HOUR
    )
    # Battery SoC projection (all optional): capacity + the live SoC entity switch the feature on; the rest
    # keep their defaults when left empty. Consumption is not asked for, it comes from the Energy dashboard.
    _optional(fields, CONF_BATTERY_CAPACITY_KWH, _KWH, s.get(CONF_BATTERY_CAPACITY_KWH))
    _optional(fields, CONF_BATTERY_SOC_ENTITY, _SOC_ENTITY, s.get(CONF_BATTERY_SOC_ENTITY))
    _optional(fields, CONF_BATTERY_MAX_CHARGE_KW, _INVERTER, s.get(CONF_BATTERY_MAX_CHARGE_KW))
    _optional(fields, CONF_BATTERY_MAX_DISCHARGE_KW, _INVERTER, s.get(CONF_BATTERY_MAX_DISCHARGE_KW))
    fields[vol.Optional(CONF_BATTERY_MIN_SOC, default=s.get(CONF_BATTERY_MIN_SOC, DEFAULT_BATTERY_MIN_SOC))] = _PERCENT
    fields[
        vol.Optional(CONF_BATTERY_EFFICIENCY, default=s.get(CONF_BATTERY_EFFICIENCY, DEFAULT_BATTERY_EFFICIENCY))
    ] = _PERCENT
    # Curtailment signal: on while the inverter is held back for a reason the sky cannot explain, so those
    # hours are not learned as low production (zero export, grid limits; a full battery is detected without it).
    _optional(fields, CONF_CURTAILMENT_ENTITY, _CURTAIL_ENTITY, s.get(CONF_CURTAILMENT_ENTITY))
    return fields


def _limit_fields(settings: dict[str, Any]) -> dict[Any, Any]:
    """The limits step: grid and inverter limits, then the battery's highest level, entities and schedules."""
    fields: dict[Any, Any] = {}
    for key, sel in (
        (CONF_EXPORT_LIMIT_KW, _INVERTER),
        (CONF_AC_LIMIT_KW, _INVERTER),
        (CONF_BATTERY_MAX_SOC, _PERCENT),
        (CONF_BATTERY_CAPACITY_ENTITY, _VALUE_ENTITY),
        (CONF_BATTERY_MIN_SOC_ENTITY, _VALUE_ENTITY),
        (CONF_BATTERY_MAX_SOC_ENTITY, _VALUE_ENTITY),
        (CONF_BATTERY_CHARGE_SCHEDULE, _SCHEDULE),
        (CONF_BATTERY_DISCHARGE_SCHEDULE, _SCHEDULE),
    ):
        _optional(fields, key, sel, settings.get(key))
    return fields


def _benchmark_fields(settings: dict[str, Any]) -> dict[Any, Any]:
    """Taking part in the public benchmark: one switch, and nothing else.

    There is no key to ask for and no address to type, so this form is a single checkbox. What
    travels, and why it has to be written down at the moment it is predicted rather than
    reconstructed later, is in benchmark.py.
    """
    return {vol.Optional(CONF_BENCHMARK_ENABLED, default=bool(settings.get(CONF_BENCHMARK_ENABLED, False))): _BOOL}


# Where the published figures live, quoted by the benchmark step. Not in the strings themselves: hassfest
# rejects a URL inside a translation file and asks for a description placeholder instead.
BENCHMARK_PAGE = "helios-ha.org/benchmark"
WEATHER_EXAMPLE = "https://weather.example.org"


class HeliosForecastConfigFlow(ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]  # HA passes `domain` to __init_subclass__
    """Config flow for Helios Solar Forecast: settings + one or more panel lines."""

    VERSION = 1

    def __init__(self) -> None:
        self._title: str = _DEFAULT_NAME
        self._settings: dict[str, Any] = {}
        self._lines: list[dict[str, Any]] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """First step: the entry-level settings and the first panel line."""
        if user_input is not None:
            self._title = user_input.get(_NAME) or _DEFAULT_NAME
            self._settings = split_settings(user_input)
            self._lines.append(split_line(user_input))
            if user_input.get(_ADD_ANOTHER):
                return await self.async_step_line()
            return self._finish()
        home_lat, home_lon = self.hass.config.latitude, self.hass.config.longitude
        fields = {vol.Optional(_NAME, default=_DEFAULT_NAME): str}
        fields.update(_line_fields(None, home_lat, home_lon, with_add_another=False))
        fields.update(_settings_fields(home_lat, home_lon))
        fields[vol.Optional(_ADD_ANOTHER, default=False)] = _BOOL
        return self.async_show_form(step_id="user", data_schema=vol.Schema(fields))

    async def async_step_line(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Repeated step: one more panel line, looping while "add another" stays ticked."""
        if user_input is not None:
            self._lines.append(split_line(user_input))
            if user_input.get(_ADD_ANOTHER):
                return await self.async_step_line()
            return self._finish()
        # The entry-level location was already collected on the first step: suggest it (falling
        # back to the Home Assistant home) rather than the raw HA home for this additional line.
        home_lat, home_lon = location_from_config(self._settings, self.hass.config.latitude, self.hass.config.longitude)
        return self.async_show_form(
            step_id="line",
            data_schema=vol.Schema(_line_fields(None, home_lat, home_lon, with_add_another=True, follows_another=True)),
            description_placeholders={"index": str(len(self._lines) + 1)},
        )

    def _finish(self) -> ConfigFlowResult:
        return self.async_create_entry(title=self._title, data=merge_entry_data(self._settings, self._lines))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:
        return HeliosForecastOptionsFlow()


class HeliosForecastOptionsFlow(OptionsFlow):
    """Edit the entry's settings and its panel lines in place, from the Configure button."""

    def __init__(self) -> None:
        # Lines kept as they are re-entered through the manage-lines loop.
        self._lines: list[dict[str, Any]] = []
        self._index: int = 0

    def _current(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    def _save(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Write the whole configuration back as the entry's data, and leave its options empty.

        Everything that reads the configuration merges data over options, so a setting typed at
        install time lives in data and an options save could only ever shadow it: clearing a field
        here left the old value in place, unreachable through the interface. Keeping one source of
        truth is what makes an empty field mean empty.
        """
        self.hass.config_entries.async_update_entry(self.config_entry, data=data, options={})
        return self.async_create_entry(title="", data={})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "lines", "limits", "weather", "benchmark"]
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Edit the entry-level settings, keeping the existing panel lines untouched."""
        current = self._current()
        if user_input is not None:
            # This form shows the installation settings only: a field left empty here is cleared, while the
            # limits, the weather source and the benchmark switch, each on a step of its own, are carried over.
            kept = {
                k: v for k, v in split_settings(current).items() if k in (*BENCHMARK_KEYS, *LIMIT_KEYS, *WEATHER_KEYS)
            }
            data = merge_entry_data({**kept, **split_settings(user_input)}, lines_from_config(current))
            return self._save(data)
        schema = vol.Schema(_settings_fields(self.hass.config.latitude, self.hass.config.longitude, settings=current))
        return self.async_show_form(step_id="settings", data_schema=schema)

    async def async_step_limits(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What holds the installation back, and the battery values that change over time.

        On a step of its own: most installations need none of it, and those who do know what they are looking for.
        """
        current = self._current()
        if user_input is not None:
            kept = {k: v for k, v in split_settings(current).items() if k not in LIMIT_KEYS}
            return self._save(merge_entry_data({**kept, **split_settings(user_input)}, lines_from_config(current)))
        return self.async_show_form(step_id="limits", data_schema=vol.Schema(_limit_fields(current)))

    async def async_step_weather(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Another weather source than the public one: a plan of the owner's, or a server that speaks the same way."""
        current = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            # Tried before it is saved. The weather in hand may be good for another hour, and a wrong key would only
            # show then, in the log.
            try:
                source = weather_source(user_input.get(CONF_WEATHER_URL), user_input.get(CONF_WEATHER_API_KEY))
            except ValueError:
                errors[CONF_WEATHER_URL] = "invalid_url"
            else:
                home = location_from_config(current, self.hass.config.latitude, self.hass.config.longitude)
                if source != WeatherSource() and not await source_answers(
                    async_get_clientsession(self.hass), *home, source
                ):
                    errors["base"] = "weather_no_answer"
            if not errors:
                kept = {k: v for k, v in split_settings(current).items() if k not in WEATHER_KEYS}
                return self._save(merge_entry_data({**kept, **split_settings(user_input)}, lines_from_config(current)))
        shown = current if user_input is None else user_input
        fields: dict[Any, Any] = {}
        _optional(fields, CONF_WEATHER_URL, _TEXT, shown.get(CONF_WEATHER_URL))
        _optional(fields, CONF_WEATHER_API_KEY, _SECRET, shown.get(CONF_WEATHER_API_KEY))
        return self.async_show_form(
            step_id="weather",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"example": WEATHER_EXAMPLE},
        )

    async def async_step_benchmark(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Join the community benchmark, or leave it.

        A menu of its own rather than a checkbox at the bottom of the settings: taking part is a
        decision, not a setting, and someone who has never heard of it should be able to find out
        what it is without reading a form of thirty other fields.
        """
        current = self._current()
        if user_input is not None:
            # The mirror of the settings step: the installation settings are carried over, the benchmark
            # switch is exactly what this form says, so leaving really leaves.
            kept = {k: v for k, v in split_settings(current).items() if k not in BENCHMARK_KEYS}
            settings = {**kept, **split_settings(user_input)}
            return self._save(merge_entry_data(settings, lines_from_config(current)))
        # The address is handed over as a placeholder rather than written into the strings: hassfest refuses a
        # literal URL in a translation file, and this is the escape it points at. One value, so the twenty-seven
        # locales cannot drift apart on where the results live.
        return self.async_show_form(
            step_id="benchmark",
            data_schema=vol.Schema(_benchmark_fields(current)),
            description_placeholders={"url": BENCHMARK_PAGE},
        )

    async def async_step_lines(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Walk the existing lines (edit / remove each), then optionally append new ones."""
        current = self._current()
        existing = lines_from_config(current)
        if user_input is not None:
            if not user_input.get(_REMOVE):
                self._lines.append(split_line(user_input))
            self._index += 1
            # Keep walking while existing lines remain to review, or the user asked to add one.
            if self._index < len(existing) or user_input.get(_ADD_ANOTHER):
                return await self.async_step_lines()
            # Never let the entry end up with zero lines (e.g. every line removed).
            lines = self._lines or existing
            return self._save(merge_entry_data(split_settings(current), lines))

        editing_existing = self._index < len(existing)
        arr = existing[self._index] if editing_existing else None
        # Auto-advance through the remaining existing lines without forcing a manual tick.
        more_existing = self._index + 1 < len(existing)
        home_lat, home_lon = location_from_config(current, self.hass.config.latitude, self.hass.config.longitude)
        return self.async_show_form(
            step_id="lines",
            data_schema=vol.Schema(
                _line_fields(
                    arr,
                    home_lat,
                    home_lon,
                    with_add_another=True,
                    add_another_default=more_existing,
                    allow_remove=editing_existing and len(existing) > 1,
                    follows_another=self._index > 0,
                )
            ),
            description_placeholders={
                "index": str(self._index + 1),
                "total": str(max(len(existing), self._index + 1)),
            },
        )
