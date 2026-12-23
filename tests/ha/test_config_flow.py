"""Tests for the config + options flow (custom_components/helios_forecast/config_flow.py).

HA-coupled: drives the real flow machinery (hass.config_entries.flow / .options) rather than
calling the flow classes directly, so schema defaults, selector validation and the show_form /
create_entry plumbing are all exercised for real.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.helios_forecast.config import (
    CONF_ARRAYS,
    CONF_BENCHMARK_ENABLED,
    CONF_BATTERY_SOC_ENTITY,
    CONF_INVERTER_MAX_KW,
    CONF_KWP,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_TRACKER,
    layout_from_config,
)
from custom_components.helios_forecast.const import DOMAIN
from pytest_homeassistant_custom_component.common import MockConfigEntry

_LINE_A = {"tilt": 30, "azimuth": 90, "kwp": 4.0, "tracker": "none"}
_LINE_B = {"tilt": 20, "azimuth": 270, "kwp": 2.0, "tracker": "none"}


async def test_user_flow_single_line(recorder_mock, hass: HomeAssistant, enable_custom_integrations) -> None:
    """No "add another" tick: one line, entry created straight away."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**_LINE_A, "add_another": False})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Helios Forecast"
    assert len(result["data"][CONF_ARRAYS]) == 1
    assert result["data"][CONF_ARRAYS][0][CONF_KWP] == 4.0
    assert result["data"][CONF_ARRAYS][0][CONF_TRACKER] == "none"


async def test_clearing_a_setting_on_the_options_form_actually_clears_it(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Everything that reads the configuration merges the entry's data over its options, so a value
    typed at install time sits in data and an options save can only shadow it. Left as two stores, a
    field the user empties keeps its old value and there is no way to reach it from the interface."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_LATITUDE: 48.85,
            CONF_LONGITUDE: 2.35,
            CONF_BATTERY_SOC_ENTITY: "sensor.old_soc",
            CONF_ARRAYS: [{"azimuth": 180.0, "tilt": 30.0, "kwp": 3.0, "tracker": "none"}],
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    await hass.config_entries.options.async_configure(result["flow_id"], {CONF_LATITUDE: 48.85, CONF_LONGITUDE: 2.35})
    await hass.async_block_till_done()

    merged = {**entry.data, **entry.options}
    assert CONF_BATTERY_SOC_ENTITY not in merged
    assert merged[CONF_ARRAYS]  # and the panel lines are still there


async def test_user_flow_add_another_loops_to_second_line(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Ticking "add another" on the first line shows a second "line" step, then finishes."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**_LINE_A, "name": "Roof", "add_another": True}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "line"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**_LINE_B, "add_another": False})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Roof"
    arrays = result["data"][CONF_ARRAYS]
    assert len(arrays) == 2
    assert arrays[0][CONF_KWP] == 4.0
    assert arrays[1][CONF_KWP] == 2.0


async def test_options_init_shows_menu(recorder_mock, hass: HomeAssistant, enable_custom_integrations) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A]})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU
    assert set(result["menu_options"]) == {"settings", "lines", "limits", "weather", "benchmark"}


async def test_options_settings_step_keeps_lines_untouched(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A, _LINE_B], CONF_INVERTER_MAX_KW: 5.0})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "settings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"inverter_max_kw": 8.0, "trend_anchor_hour": 6, "battery_min_soc": 10, "battery_efficiency": 90},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_INVERTER_MAX_KW] == 8.0
    assert entry.data[CONF_ARRAYS] == [_LINE_A, _LINE_B]


async def test_options_lines_step_edits_and_removes(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Walking a 2-line entry: edit the first, remove the second -> one line survives."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A, _LINE_B]})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lines"})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "lines"
    assert result["description_placeholders"] == {"index": "1", "total": "2"}

    # Editing line 1: change its tilt, do not remove, no explicit add_another (defaults True: more_existing).
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**_LINE_A, "tilt": 45, "remove_this_line": False}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["description_placeholders"]["index"] == "2"

    # Line 2: remove it instead of keeping it.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**_LINE_B, "remove_this_line": True, "add_another": False}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    arrays = entry.data[CONF_ARRAYS]
    assert len(arrays) == 1
    assert arrays[0]["tilt"] == 45


async def test_options_lines_step_removing_every_line_keeps_existing(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Removing every line in the walk must not leave the entry with zero lines."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A, _LINE_B]})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lines"})

    result = await hass.config_entries.options.async_configure(result["flow_id"], {**_LINE_A, "remove_this_line": True})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**_LINE_B, "remove_this_line": True, "add_another": False}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_ARRAYS] == [_LINE_A, _LINE_B]


async def test_options_lines_step_can_append_a_new_line(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """A single-line entry: keep the existing line, tick add_another, append a second."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A]})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lines"})
    # Only one existing line: no remove toggle offered.
    assert "remove_this_line" not in result["data_schema"].schema

    result = await hass.config_entries.options.async_configure(result["flow_id"], {**_LINE_A, "add_another": True})
    assert result["type"] == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(result["flow_id"], {**_LINE_B, "add_another": False})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert len(entry.data[CONF_ARRAYS]) == 2


async def test_options_settings_step_decimal_latitude_longitude_roundtrip(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Latitude/longitude go through NumberSelectors: a decimal value must survive the round-trip
    through the real schema at full precision, the way it does for kWp (regression for the same
    browser-locale misparsing class of bug)."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A]})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    assert result["type"] == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_LATITUDE: 45.7597,
            CONF_LONGITUDE: 4.8422,
            "trend_anchor_hour": 6,
            "battery_min_soc": 10,
            "battery_efficiency": 90,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_LATITUDE] == 45.7597
    assert entry.data[CONF_LONGITUDE] == 4.8422


async def test_options_lines_step_per_line_coordinate_override(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Two-line entry: line 2 sets an explicit lat/lon override, line 1 leaves it blank.

    layout_from_config must carry line 2's override through to PvLayout.coords while line 1
    stays None, so it falls back to the entry-level home coordinates downstream.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A, _LINE_B]})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lines"})
    assert result["type"] == FlowResultType.FORM

    # Line 1: no coordinate override.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**_LINE_A, "remove_this_line": False}
    )
    assert result["type"] == FlowResultType.FORM

    # Line 2: an explicit override, far enough from the entry's home to matter.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**_LINE_B, CONF_LATITUDE: 43.2965, CONF_LONGITUDE: 5.3698, "remove_this_line": False, "add_another": False},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY

    layout = layout_from_config(entry.data)
    assert layout.coords == [None, (43.2965, 5.3698)]


# --- the benchmark opt-in ------------------------------------------------------------------------

# It is the point of the release, and it is one checkbox on a step of its own, so the three ways it
# could silently go missing each get a test: it must not be lost when the settings are saved, it must
# come back ticked for an installation that already takes part, and leaving must really leave.


async def test_saving_the_settings_leaves_the_benchmark_opt_in_alone(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """A contributor who edits any setting stays a contributor: the box lives on another form."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A], CONF_BENCHMARK_ENABLED: True, CONF_INVERTER_MAX_KW: 5.0}
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"inverter_max_kw": 8.0, "trend_anchor_hour": 6, "battery_min_soc": 10, "battery_efficiency": 90},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_INVERTER_MAX_KW] == 8.0
    assert entry.data[CONF_BENCHMARK_ENABLED] is True


async def test_the_benchmark_step_opens_on_the_value_already_stored(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    """An installation that already takes part sees the box ticked, or it would quietly opt out."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A], CONF_BENCHMARK_ENABLED: True})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "benchmark"})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "benchmark"
    marker = next(k for k in result["data_schema"].schema if str(k) == CONF_BENCHMARK_ENABLED)
    assert marker.default() is True


async def test_the_benchmark_step_joins_and_leaves_without_touching_anything_else(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A], CONF_INVERTER_MAX_KW: 5.0})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "benchmark"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_BENCHMARK_ENABLED: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_BENCHMARK_ENABLED] is True
    assert entry.data[CONF_INVERTER_MAX_KW] == 5.0
    assert entry.data[CONF_ARRAYS] == [_LINE_A]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "benchmark"})
    await hass.config_entries.options.async_configure(result["flow_id"], {CONF_BENCHMARK_ENABLED: False})
    assert entry.data.get(CONF_BENCHMARK_ENABLED) is False
    assert entry.data[CONF_INVERTER_MAX_KW] == 5.0


async def test_options_limits_and_settings_each_keep_the_other_s_fields(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A], CONF_INVERTER_MAX_KW: 5.0})
    entry.add_to_hass(hass)

    async def save(step: str, values: dict) -> None:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
        assert result["step_id"] == step
        result = await hass.config_entries.options.async_configure(result["flow_id"], values)
        assert result["type"] == FlowResultType.CREATE_ENTRY

    await save("limits", {"export_limit_kw": 0, "battery_max_soc": 80, "battery_charge_schedule": "schedule.free"})
    assert entry.data[CONF_INVERTER_MAX_KW] == 5.0 and entry.data["export_limit_kw"] == 0
    await save("settings", {"trend_anchor_hour": 6, "battery_min_soc": 10, "battery_efficiency": 90})
    assert CONF_INVERTER_MAX_KW not in entry.data and entry.data["battery_charge_schedule"] == "schedule.free"
    await save("limits", {})
    assert "export_limit_kw" not in entry.data and entry.data[CONF_ARRAYS] == [_LINE_A]


async def test_options_weather_source_is_tried_before_it_is_kept(
    recorder_mock, hass: HomeAssistant, enable_custom_integrations, monkeypatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ARRAYS: [_LINE_A], CONF_INVERTER_MAX_KW: 5.0})
    entry.add_to_hass(hass)
    answers = AsyncMock(return_value=False)
    monkeypatch.setattr("custom_components.helios_forecast.config_flow.source_answers", answers)

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "weather"})

    async def submit(values: dict) -> dict:
        return await hass.config_entries.options.async_configure(flow["flow_id"], values)

    assert (await submit({"weather_url": "not an address"}))["errors"] == {"weather_url": "invalid_url"}
    answers.assert_not_awaited()
    assert (await submit({"weather_url": "http://meteo.lan"}))["errors"] == {"base": "weather_no_answer"}
    assert "weather_url" not in entry.data

    answers.return_value = True
    result = await submit({"weather_url": "http://meteo.lan", "weather_api_key": "secret"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data["weather_url"] == "http://meteo.lan" and entry.data[CONF_INVERTER_MAX_KW] == 5.0

    # Emptied, it goes back to the public service, which needs no trying.
    answers.reset_mock()
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "weather"})
    assert (await submit({}))["type"] == FlowResultType.CREATE_ENTRY
    assert not {"weather_url", "weather_api_key"} & set(entry.data)
    answers.assert_not_awaited()
