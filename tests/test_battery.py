"""Tests for the battery state-of-charge projection."""

from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import pytest  # noqa: E402

from custom_components.helios_forecast.battery import BatterySocPoint, project_battery_soc, soc_extreme, walk  # noqa: E402
from custom_components.helios_forecast.config import INF, BatteryConfig, GridLimits  # noqa: E402
from custom_components.helios_forecast.consumption import ConsumptionProfile  # noqa: E402
from custom_components.helios_forecast.forecast import ForecastPoint  # noqa: E402

_UTC = timezone.utc
_NOW = datetime(2026, 1, 5, 12, tzinfo=_UTC)


def _config(**kw) -> BatteryConfig:
    base = dict(
        capacity_kwh=10.0,
        soc_entity="sensor.soc",
        max_charge_w=INF,
        max_discharge_w=INF,
        min_soc_frac=0.0,
        efficiency=0.9,
    )
    base.update(kw)
    return BatteryConfig(**base)


def _flat_load(watts: float) -> ConsumptionProfile:
    return ConsumptionProfile(slot_w={}, hour_w={}, overall_w=watts, samples=1)


def _points(pv_watts: list[float]) -> list[ForecastPoint]:
    return [ForecastPoint(t=_NOW + timedelta(minutes=15 * i), pv_w=w, pv_raw_w=w) for i, w in enumerate(pv_watts)]


def _project(pv_watts, load_w, **cfg):
    return project_battery_soc(_config(**cfg), 0.5, _points(pv_watts), _flat_load(load_w), now=_NOW, tz=_UTC)


def test_surplus_charges_with_efficiency() -> None:
    # 4000 W surplus for 15 min = 1000 Wh at the terminals; sqrt(0.9) is stored.
    soc = _project([4000.0], load_w=0.0)
    stored = 1000.0 * math.sqrt(0.9)
    assert soc[0].soc == round((5000.0 + stored) / 10000.0 * 100.0, 2)


def test_deficit_discharges_with_efficiency() -> None:
    # 4000 W deficit for 15 min = 1000 Wh at the terminals; more is drawn from the cells.
    soc = _project([0.0], load_w=4000.0)
    drawn = 1000.0 / math.sqrt(0.9)
    assert soc[0].soc == round((5000.0 - drawn) / 10000.0 * 100.0, 2)


def test_reserve_floor_holds() -> None:
    soc = _project([0.0], load_w=1_000_000.0, min_soc_frac=0.2)
    assert soc[0].soc == 20.0


def test_a_battery_below_its_reserve_is_projected_from_the_charge_it_holds() -> None:
    """A reserve is where discharging stops, not a floor the charge is assumed to be at. Read up to
    it, the projection starts the chart above the level the house is actually looking at, and every
    hour after it inherits energy the battery does not have."""
    soc = project_battery_soc(
        _config(min_soc_frac=0.2), 0.05, _points([0.0, 0.0]), _flat_load(1000.0), now=_NOW, tz=_UTC
    )
    assert soc[0].soc == 5.0  # not 20.0
    assert soc[1].soc == 5.0  # and it does not discharge below itself either


def test_a_battery_below_its_reserve_still_charges() -> None:
    # Nothing about being under the reserve stops the sun putting energy back in.
    soc = project_battery_soc(_config(min_soc_frac=0.2), 0.05, _points([4000.0]), _flat_load(0.0), now=_NOW, tz=_UTC)
    assert soc[0].soc > 5.0


def test_the_load_is_read_at_the_local_hour_of_each_step() -> None:
    """The consumption profile is keyed by local weekday and hour, and the forecast points are UTC.
    Dropping the conversion reads the wrong slot at every offset but zero."""
    berlin = ZoneInfo("Europe/Berlin")
    # 12:00 UTC in January is 13:00 in Berlin: 400 W there, and a wall at the UTC hour it must not read.
    profile = ConsumptionProfile(slot_w={}, hour_w={13: 400.0, 12: 40_000.0}, overall_w=0.0, samples=1)
    soc = project_battery_soc(_config(), 0.5, _points([0.0]), profile, now=_NOW, tz=berlin)
    drawn = 400.0 * 0.25 / math.sqrt(0.9)
    assert soc[0].soc == round((5000.0 - drawn) / 10000.0 * 100.0, 2)


def test_full_capacity_caps() -> None:
    soc = _project([1_000_000.0], load_w=0.0)
    assert soc[0].soc == 100.0


def test_charge_power_cap_limits_the_step() -> None:
    # Cap at 500 W: only 125 Wh reaches the terminals in 15 min, whatever the surplus.
    soc = _project([9000.0], load_w=0.0, max_charge_w=500.0)
    stored = 125.0 * math.sqrt(0.9)
    assert soc[0].soc == round((5000.0 + stored) / 10000.0 * 100.0, 2)


def test_unit_efficiency_is_lossless() -> None:
    soc = _project([4000.0], load_w=0.0, efficiency=1.0)
    assert soc[0].soc == round((5000.0 + 1000.0) / 10000.0 * 100.0, 2)


def test_zero_capacity_yields_no_projection() -> None:
    soc = _project([4000.0], load_w=0.0, capacity_kwh=0.0)
    assert soc == []


def test_multistep_accumulation_compounds_across_steps() -> None:
    # Lossless, 1000 W surplus for 15 min = 250 Wh added each step, on top of the previous step's
    # result (not reset every iteration).
    soc = _project([1000.0] * 4, load_w=0.0, efficiency=1.0)
    assert [p.soc for p in soc] == [52.5, 55.0, 57.5, 60.0]


def test_multistep_stays_capped_once_full() -> None:
    # A huge surplus fills a small battery on the first step; later steps must hold at 100%,
    # not overflow the running soc_wh past the capacity clamp.
    soc = _project([50_000.0] * 3, load_w=0.0, efficiency=1.0, capacity_kwh=1.0)
    assert [p.soc for p in soc] == [100.0, 100.0, 100.0]


def test_a_step_lasts_the_time_to_the_next_point_not_the_declared_cadence() -> None:
    # Points spaced 30 min apart while step_minutes declares 15. The first step must integrate the
    # 30 minutes it really lasts; only the last one, having no successor, falls back on the 15.
    points = [
        ForecastPoint(t=_NOW, pv_w=4000.0, pv_raw_w=4000.0),
        ForecastPoint(t=_NOW + timedelta(minutes=30), pv_w=4000.0, pv_raw_w=4000.0),
    ]
    soc = project_battery_soc(_config(), 0.5, points, _flat_load(0.0), now=_NOW, tz=_UTC, step_minutes=15)
    stored = math.sqrt(0.9) / 10_000.0 * 100.0  # percent per Wh at the terminals
    assert soc[0].soc == pytest.approx(50.0 + 2000.0 * stored, abs=0.01)  # 4000 W over 30 min
    assert soc[1].soc == pytest.approx(soc[0].soc + 1000.0 * stored, abs=0.01)  # then the declared 15


def test_horizon_window_excludes_out_of_range_points() -> None:
    points = [
        ForecastPoint(t=_NOW - timedelta(minutes=15), pv_w=0.0, pv_raw_w=0.0),  # before now
        ForecastPoint(t=_NOW, pv_w=0.0, pv_raw_w=0.0),
        ForecastPoint(t=_NOW + timedelta(minutes=15), pv_w=0.0, pv_raw_w=0.0),
        ForecastPoint(t=_NOW + timedelta(hours=24), pv_w=0.0, pv_raw_w=0.0),  # at the horizon end (excluded)
    ]
    soc = project_battery_soc(_config(), 0.5, points, _flat_load(0.0), now=_NOW, tz=_UTC)
    assert [p.t for p in soc] == [_NOW, _NOW + timedelta(minutes=15)]


# --- daylight saving ------------------------------------------------------------------------
#
# The forecast series is built on the local clock, so a local day carries 96 quarter-hour points
# whether it is 23, 24 or 25 real hours long. Integrating each of them as a fixed quarter of an
# hour loses a whole hour of house load in autumn and counts one twice in spring, which is around
# 7 points of state of charge on a 9.8 kWh battery at a 700 W night load.

_BERLIN = ZoneInfo("Europe/Berlin")


def _local_day(day: datetime) -> list[ForecastPoint]:
    """96 wall-clock quarter-hours from local midnight, exactly as the series builder walks them."""
    t = datetime(day.year, day.month, day.day, tzinfo=_BERLIN)
    points = []
    for _ in range(96):
        points.append(ForecastPoint(t=t, pv_w=0.0, pv_raw_w=0.0))
        t += timedelta(minutes=15)
    return points


def _drawn_kwh(points: list[ForecastPoint], load_w: float) -> float:
    """Energy the projection takes out of a battery large enough that nothing clamps."""
    config = _config(capacity_kwh=1000.0, min_soc_frac=0.0, efficiency=1.0)
    soc = project_battery_soc(config, 1.0, points, _flat_load(load_w), now=points[0].t, tz=_BERLIN, horizon_hours=48)
    return (1.0 - soc[-1].soc / 100.0) * 1000.0


def test_an_ordinary_day_is_integrated_over_its_24_hours() -> None:
    assert _drawn_kwh(_local_day(datetime(2026, 9, 10)), 700.0) == pytest.approx(16.8, abs=0.01)


def test_the_hour_daylight_saving_adds_in_autumn_is_integrated() -> None:
    # 25 October 2026 is 25 real hours long: 02:45+02:00 is followed by 03:00+01:00, 75 minutes later.
    assert _drawn_kwh(_local_day(datetime(2026, 10, 25)), 700.0) == pytest.approx(17.5, abs=0.01)


def test_the_hour_daylight_saving_removes_in_spring_is_not_counted() -> None:
    # 28 March 2027 is 23 real hours long: the four points from 02:00 to 02:45 name local times that
    # do not exist and land on the same instants as 03:00 to 03:45.
    assert _drawn_kwh(_local_day(datetime(2027, 3, 28)), 700.0) == pytest.approx(16.1, abs=0.01)


def test_an_instant_named_twice_is_projected_once() -> None:
    # The spring series holds 96 local quarter-hours but only 92 real instants, and a curve that
    # doubles back on itself would draw four points on top of four others.
    points = _local_day(datetime(2027, 3, 28))
    soc = project_battery_soc(_config(), 0.5, points, _flat_load(0.0), now=points[0].t, tz=_BERLIN, horizon_hours=48)
    instants = [p.t.timestamp() for p in soc]
    assert len(points) == 96
    assert len(instants) == 92
    assert instants == sorted(set(instants))


def test_the_time_of_the_highest_level_does_not_change_day_at_every_refresh() -> None:
    """Full on both days of the horizon: the first one is the answer, whichever is ahead by a hair (#100)."""
    noon = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)
    tomorrow = noon + timedelta(days=1)
    for today_level, tomorrow_level in ((100.0, 99.8), (99.8, 100.0)):
        points = [
            BatterySocPoint(noon - timedelta(hours=3), 60.0),
            BatterySocPoint(noon, today_level),
            BatterySocPoint(noon + timedelta(hours=12), 20.0),
            BatterySocPoint(tomorrow, tomorrow_level),
        ]
        assert soc_extreme(points, "max") == (100.0, noon)
        assert soc_extreme(points, "min") == (20.0, noon + timedelta(hours=12))
    # A level that is really higher tomorrow is still tomorrow's.
    assert soc_extreme([BatterySocPoint(noon, 70.0), BatterySocPoint(tomorrow, 90.0)], "max") == (90.0, tomorrow)


# --- the highest level, programmed windows, and the room for production ------------------------------


def test_a_battery_told_to_stop_at_80_percent_stops_there() -> None:
    soc = _project([8000.0] * 8, load_w=0.0, max_soc_frac=0.8)
    assert max(p.soc for p in soc) == soc[-1].soc == 80.0


def test_a_level_above_the_highest_one_holds_and_is_not_thrown_away() -> None:
    points = _points([5000.0] * 4)
    soc = project_battery_soc(_config(max_soc_frac=0.8), 0.95, points, _flat_load(0.0), now=_NOW, tz=_UTC)
    assert [p.soc for p in soc] == [95.0] * 4


def test_a_free_tariff_charges_whatever_the_sun_does() -> None:
    """Three free hours at midday, at the charge power configured (#65)."""

    def free(local: datetime) -> bool:
        return 12 <= local.hour < 15

    soc = project_battery_soc(
        _config(max_charge_w=1000.0, efficiency=1.0),
        0.2,
        _points([0.0] * 16),
        _flat_load(400.0),
        now=_NOW,
        tz=_UTC,
        charging=free,
    )
    assert soc[11].soc == 50.0  # 20 % and three hours at 1 kW, the house on the grid meanwhile
    assert soc[15].soc == 46.0  # then the house again


def test_a_programmed_charge_without_a_power_limit_takes_two_hours() -> None:
    soc = project_battery_soc(
        _config(efficiency=1.0), 0.0, _points([0.0] * 9), _flat_load(0.0), now=_NOW, tz=_UTC, charging=lambda _t: True
    )
    assert [soc[3].soc, soc[7].soc, soc[8].soc] == [50.0, 100.0, 100.0]


def test_a_forced_discharge_stops_at_the_reserve() -> None:
    soc = project_battery_soc(
        _config(min_soc_frac=0.1, max_discharge_w=4000.0, efficiency=1.0),
        0.5,
        _points([0.0] * 8),
        _flat_load(0.0),
        now=_NOW,
        tz=_UTC,
        discharging=lambda _t: True,
    )
    assert [soc[0].soc, soc[-1].soc] == [40.0, 10.0]


def _rooms(pv: list[float], load: float, limits: GridLimits, start: float = 0.5, **cfg) -> list[float]:
    config = _config(efficiency=1.0, **cfg) if cfg.pop("battery", True) else None
    steps = walk(config, start, _points(pv), _flat_load(load), now=_NOW, tz=_UTC, horizon_hours=24, limits=limits)
    return [step.room_w for step in steps]


def test_the_room_closes_when_the_battery_is_full() -> None:
    """Zero export: the sun has the battery to go to until it is full, then only the house."""
    rooms = _rooms([4000.0] * 6, 1000.0, GridLimits(export_w=0.0), start=0.85, max_charge_w=3000.0)
    assert rooms[0] == 4000.0 and rooms[1] == 4000.0
    assert rooms[2:] == [1000.0] * 4


def test_the_room_without_a_battery_is_the_house_and_the_grid() -> None:
    assert _rooms([5000.0], 600.0, GridLimits(export_w=0.0), battery=False) == [600.0]
    assert _rooms([5000.0], 600.0, GridLimits(export_w=2000.0), battery=False) == [2600.0]


def test_behind_an_ac_limit_the_battery_takes_what_the_inverter_cannot_pass() -> None:
    """The 3.6 kW of panels on 1.2 kW of AC that opened #46."""
    rooms = _rooms([3600.0] * 3, 2000.0, GridLimits(ac_w=1200.0), start=0.94)
    assert rooms[0] == 1200.0 + 2400.0  # 600 Wh left, over a quarter of an hour
    assert rooms[1:] == [1200.0, 1200.0]


def test_a_forced_discharge_only_goes_where_something_takes_it() -> None:
    """Found in review: with no right to export, a battery forced to empty has the house and nothing else."""

    def left(pv: float, limits: GridLimits) -> float:
        config = _config(max_discharge_w=5000.0, efficiency=1.0)
        steps = walk(
            config,
            1.0,
            _points([pv] * 8),
            _flat_load(300.0),
            now=_NOW,
            tz=_UTC,
            horizon_hours=2,
            limits=limits,
            discharging=lambda _t: True,
        )
        return steps[-1].soc

    assert left(0.0, GridLimits(export_w=0.0)) == 94.0  # two hours of 300 W
    assert left(300.0, GridLimits(export_w=0.0)) == 100.0  # the sun already serves the house
    assert left(0.0, GridLimits(export_w=700.0)) == 80.0
    assert left(0.0, GridLimits()) == 0.0
