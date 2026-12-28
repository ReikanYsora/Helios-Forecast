"""Tests for deriving the home consumption profile from the Energy dashboard."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from custom_components.helios_forecast.consumption import (  # noqa: E402
    ConsumptionSources,
    build_consumption_profile,
    consumption_sources,
)
from custom_components.helios_forecast.solar.residual import ProductionBucket  # noqa: E402

_UTC = timezone.utc


def _bucket(dt: datetime, kwh: float) -> ProductionBucket:
    ms = dt.timestamp() * 1000.0
    return ProductionBucket(start_ms=ms, end_ms=ms + 3600_000.0, kwh=kwh)


def test_sources_signs_solar_grid_battery() -> None:
    prefs = {
        "energy_sources": [
            {"type": "solar", "stat_energy_from": "sensor.pv"},
            {"type": "battery", "stat_energy_from": "sensor.bat_out", "stat_energy_to": "sensor.bat_in"},
            {
                "type": "grid",
                "flow_from": [{"stat_energy_from": "sensor.import"}],
                "flow_to": [{"stat_energy_to": "sensor.export"}],
            },
        ]
    }
    signed = consumption_sources(prefs).signed
    assert signed == {
        "sensor.pv": 1,
        "sensor.bat_out": 1,  # discharge adds to consumption
        "sensor.bat_in": -1,  # charge subtracts
        "sensor.import": 1,
        "sensor.export": -1,
    }


def test_sources_grid_flow_lists() -> None:
    prefs = {
        "energy_sources": [
            {
                "type": "grid",
                "flow_from": [{"stat_energy_from": "sensor.import"}],
                "flow_to": [{"stat_energy_to": "sensor.export"}],
            }
        ]
    }
    assert consumption_sources(prefs).signed == {"sensor.import": 1, "sensor.export": -1}


def test_sources_grid_unified_top_level_meters() -> None:
    # The unified Energy source format (HA 2026.9 and later) writes the meters at the top level
    # instead of the flow lists; both directions must survive, or home consumption loses the grid.
    prefs = {
        "energy_sources": [
            {
                "type": "grid",
                "stat_energy_from": "sensor.import",
                "stat_energy_to": "sensor.export",
            }
        ]
    }
    got = consumption_sources(prefs)
    assert got.signed == {"sensor.import": 1, "sensor.export": -1}
    assert (got.grid_import, got.grid_export) == (["sensor.import"], ["sensor.export"])


def test_sources_battery_measured_per_direction() -> None:
    # Since HA 2026.12 a battery can be measured per direction instead of in total. The names read the
    # other way round: "from_grid" and "from_solar" charge it, "to_home" and "to_grid" discharge it.
    prefs = {
        "energy_sources": [
            {
                "type": "battery",
                "stat_energy_from_grid": "sensor.grid_to_bat",
                "stat_energy_from_solar": "sensor.pv_to_bat",
                "stat_energy_to_home": "sensor.bat_to_home",
                "stat_energy_to_grid": "sensor.bat_to_grid",
            }
        ]
    }
    got = consumption_sources(prefs)
    assert got.signed == {
        "sensor.bat_to_home": 1,
        "sensor.bat_to_grid": 1,
        "sensor.grid_to_bat": -1,
        "sensor.pv_to_bat": -1,
    }
    assert sorted(got.battery) == sorted(got.signed)


def test_sources_battery_with_only_some_directions() -> None:
    # Home Assistant asks for one charge and one discharge direction at least; the others stay out.
    prefs = {
        "energy_sources": [
            {
                "type": "battery",
                "stat_energy_from_solar": "sensor.pv_to_bat",
                "stat_energy_to_home": "sensor.bat_to_home",
            }
        ]
    }
    got = consumption_sources(prefs)
    assert got.signed == {"sensor.bat_to_home": 1, "sensor.pv_to_bat": -1}
    assert got.battery == ["sensor.bat_to_home", "sensor.pv_to_bat"]


def test_sources_missing_pieces_drop_out() -> None:
    assert consumption_sources(None).signed == {}
    assert consumption_sources({}).signed == {}
    # A grid source with only import configured yields just that id.
    prefs = {"energy_sources": [{"type": "grid", "flow_from": [{"stat_energy_from": "sensor.import"}], "flow_to": []}]}
    assert consumption_sources(prefs).signed == {"sensor.import": 1}


def test_profile_signed_sum_per_hour_to_watts() -> None:
    # Monday 10:00, two ids: +1 (production 3 kWh) and -1 (export 1 kWh) -> net 2 kWh -> 2000 W.
    monday_10 = datetime(2026, 1, 5, 10, tzinfo=_UTC)
    sources = ConsumptionSources(signed={"a": 1, "b": -1})
    buckets = {"a": [_bucket(monday_10, 3.0)], "b": [_bucket(monday_10, 1.0)]}
    profile = build_consumption_profile(sources, buckets, _UTC)
    assert profile is not None
    assert abs(profile.at(monday_10) - 2000.0) < 1e-9


def test_profile_is_the_same_for_a_battery_in_total_or_per_direction() -> None:
    # Noon: 2 kWh of sun, 1.5 of them into the battery. Evening: the battery gives 0.4 kWh to the home.
    noon = datetime(2026, 1, 5, 12, tzinfo=_UTC)
    evening = datetime(2026, 1, 5, 19, tzinfo=_UTC)
    solar = {"type": "solar", "stat_energy_from": "sensor.pv"}
    in_total = {"type": "battery", "stat_energy_from": "sensor.out", "stat_energy_to": "sensor.in"}
    per_direction = {"type": "battery", "stat_energy_from_solar": "sensor.in", "stat_energy_to_home": "sensor.out"}
    buckets = {
        "sensor.pv": [_bucket(noon, 2.0), _bucket(evening, 0.0)],
        "sensor.in": [_bucket(noon, 1.5), _bucket(evening, 0.0)],
        "sensor.out": [_bucket(noon, 0.0), _bucket(evening, 0.4)],
    }
    for battery in (in_total, per_direction):
        sources = consumption_sources({"energy_sources": [solar, battery]})
        profile = build_consumption_profile(sources, buckets, _UTC)
        assert profile is not None
        assert abs(profile.at(noon) - 500.0) < 1e-9
        assert abs(profile.at(evening) - 400.0) < 1e-9


def test_profile_floors_negative_net_at_zero() -> None:
    monday_10 = datetime(2026, 1, 5, 10, tzinfo=_UTC)
    sources = ConsumptionSources(signed={"a": 1, "b": -1})
    buckets = {"a": [_bucket(monday_10, 1.0)], "b": [_bucket(monday_10, 3.0)]}  # net -2 kWh
    profile = build_consumption_profile(sources, buckets, _UTC)
    assert profile is not None
    assert profile.at(monday_10) == 0.0


def test_profile_averages_same_slot_and_falls_back() -> None:
    m1 = datetime(2026, 1, 5, 10, tzinfo=_UTC)  # Monday 10:00
    m2 = datetime(2026, 1, 12, 10, tzinfo=_UTC)  # next Monday 10:00, same slot
    sources = ConsumptionSources(signed={"load": 1})
    buckets = {"load": [_bucket(m1, 1.0), _bucket(m2, 2.0)]}
    profile = build_consumption_profile(sources, buckets, _UTC)
    assert profile is not None
    # Slot (Mon 10) is the average of 1000 and 2000 W.
    assert abs(profile.at(m1) - 1500.0) < 1e-9
    # Same hour, different weekday: no slot, falls back to the hour-10 average.
    tuesday_10 = datetime(2026, 1, 6, 10, tzinfo=_UTC)
    assert abs(profile.at(tuesday_10) - 1500.0) < 1e-9
    # Unknown hour: falls back to the overall average.
    tuesday_3 = datetime(2026, 1, 6, 3, tzinfo=_UTC)
    assert abs(profile.at(tuesday_3) - 1500.0) < 1e-9


def test_profile_partial_source_missing_from_buckets() -> None:
    # "b" is signed but never fetched (e.g. a failed history call): it must drop out silently
    # rather than crash, leaving the profile built from whatever sources did come back.
    monday_10 = datetime(2026, 1, 5, 10, tzinfo=_UTC)
    sources = ConsumptionSources(signed={"a": 1, "b": -1})
    buckets = {"a": [_bucket(monday_10, 3.0)]}
    profile = build_consumption_profile(sources, buckets, _UTC)
    assert profile is not None
    assert abs(profile.at(monday_10) - 3000.0) < 1e-9


def test_profile_none_without_history() -> None:
    sources = ConsumptionSources(signed={"load": 1})
    assert build_consumption_profile(sources, {}, _UTC) is None


# --- per-source coverage and the sparse-source correction ---------------------------------------


def _hours(day: int, n: int) -> list:
    base = datetime(2026, 6, day, 0, tzinfo=_UTC)
    return [datetime.fromtimestamp(base.timestamp() + h * 3600, _UTC) for h in range(n)]


def test_coverage_names_each_source_share_of_the_hours() -> None:
    from custom_components.helios_forecast.consumption import source_coverage

    hours = _hours(1, 48)
    sources = ConsumptionSources(signed={"sensor.import": 1, "sensor.bat_out": 1})
    buckets = {
        "sensor.import": [_bucket(h, 0.5) for h in hours],
        "sensor.bat_out": [_bucket(h, 0.3) for h in hours[:12]],
    }
    cov = source_coverage(sources, buckets)
    assert cov["sensor.import"] == 1.0
    assert abs(cov["sensor.bat_out"] - 0.25) < 1e-9


def test_sparse_source_restricts_the_profile_to_the_hours_it_covers() -> None:
    # Grid import every hour at 0.24 kWh; battery discharge 0.5 kWh but only for the first 6 hours of
    # each day (a quarter coverage). Diluted, the night load looks like 240 + 125 W; corrected, 740 W.
    hours = _hours(1, 96)
    sources = ConsumptionSources(signed={"sensor.import": 1, "sensor.bat_out": 1})
    buckets = {
        "sensor.import": [_bucket(h, 0.24) for h in hours],
        "sensor.bat_out": [_bucket(h, 0.5) for h in hours if h.hour < 6],
    }
    profile = build_consumption_profile(sources, buckets, _UTC)
    assert profile is not None
    assert profile.samples == 24  # 4 days x 6 covered hours
    assert abs(profile.overall_w - 740.0) < 1e-6
    assert abs(profile.coverage["sensor.bat_out"] - 0.25) < 1e-9


def test_well_covered_sources_keep_every_hour() -> None:
    hours = _hours(1, 48)
    sources = ConsumptionSources(signed={"sensor.import": 1, "sensor.export": -1})
    buckets = {
        "sensor.import": [_bucket(h, 0.4) for h in hours],
        "sensor.export": [_bucket(h, 0.1) for h in hours[:40]],  # 83 %: not sparse
    }
    profile = build_consumption_profile(sources, buckets, _UTC)
    assert profile is not None
    assert profile.samples == 48


def test_the_battery_meters_are_told_apart() -> None:
    prefs = {"energy_sources": [{"type": "battery", "stat_energy_from": "sensor.out", "stat_energy_to": "sensor.in"}]}
    assert consumption_sources(prefs).battery == ["sensor.out", "sensor.in"]
    assert consumption_sources({}).battery == []
