"""Snow on the panels, as opposed to snow on the ground (#103)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from custom_components.helios_forecast.analog import build_library
from custom_components.helios_forecast.forecast import build_forecast_series
from custom_components.helios_forecast.openmeteo import WeatherSeries
from custom_components.helios_forecast.solar.irradiance import PanelOrientation
from custom_components.helios_forecast.solar.power import PvLayout
from custom_components.helios_forecast.solar.residual import ProductionBucket
from custom_components.helios_forecast.solar.snow import (
    SNOW_MIN_FACTOR,
    layout_snow_factors,
    snow_factors,
    snowy_hours,
)

DAY = 24


def _after_a_fall(days: int, tilt: float, *, air: float = 0.1, sun: float = 0.0, fall: float = 5.0) -> list[float]:
    """A dry, then one snowy hour, then ``days`` of ground that stays white."""
    n = 1 + days * DAY
    return snow_factors([0.0, fall] + [0.0] * (n - 1), [0.0] + [0.05] * n, [air] * (n + 1), [sun] * (n + 1), tilt)


def test_a_snowfall_covers_every_panel() -> None:
    for tilt in (0.0, 10.0, 45.0, 90.0):
        factors = _after_a_fall(0, tilt, air=-10.0)
        assert factors[0] == 1.0
        assert factors[1] == SNOW_MIN_FACTOR


def test_pitched_panels_clear_within_days_while_the_ground_stays_white() -> None:
    """The defect: a white ground held the forecast down for as long as it lasted."""
    assert _after_a_fall(3, 45.0)[-1] == 1.0
    assert _after_a_fall(3, 80.0)[-1] == 1.0
    day_one = [_after_a_fall(1, tilt)[-1] for tilt in (0.0, 10.0, 30.0, 45.0, 80.0)]
    assert day_one == sorted(day_one) and len(set(day_one)) == 5  # the steeper, the sooner
    assert day_one[0] == SNOW_MIN_FACTOR  # a flat panel waits for the thaw


def test_a_thaw_clears_a_flat_panel_too() -> None:
    """Found in review: with sliding alone, ten days at +8 degC left a flat roof covered while the ground was white."""
    deep = {"fall": 20.0}
    assert _after_a_fall(1, 0.0, air=8.0, **deep)[-1] == 1.0
    assert _after_a_fall(1, 0.0, air=1.0, **deep)[-1] == SNOW_MIN_FACTOR
    assert _after_a_fall(6, 0.0, air=1.0, **deep)[-1] == 1.0
    assert _after_a_fall(10, 0.0, air=-1.0, **deep)[-1] == SNOW_MIN_FACTOR
    white = [0.2] * (3 * DAY)  # and so does a history that begins on white ground
    assert snow_factors([0.0] * len(white), white, [6.0] * len(white), [0.0] * len(white), 0.0)[-1] == 1.0


def test_a_tracker_sheds_like_a_steep_panel() -> None:
    weather = _weather()
    parked = PvLayout([PanelOrientation(0.0, 180.0, "dual")], [1.0], [None], 10.0)
    assert layout_snow_factors(weather, parked) == layout_snow_factors(weather, _layout(45.0))


def test_snow_holds_in_the_cold_and_slides_in_the_sun() -> None:
    assert _after_a_fall(5, 45.0, air=-3.0)[-1] == SNOW_MIN_FACTOR
    assert _after_a_fall(5, 45.0, air=-3.0, sun=400.0)[-1] == 1.0


def test_a_dusting_covers_nothing_and_a_slow_fall_does() -> None:
    white = [0.02] * DAY
    clear_start = [0.0] + white
    cold, dark = [-5.0] * (DAY + 1), [0.0] * (DAY + 1)
    assert snow_factors([0.1] + [0.0] * DAY, clear_start, cold, dark, 45.0)[-1] == 1.0
    assert snow_factors([0.0] + [0.2] * DAY, clear_start, cold, dark, 45.0)[-1] == SNOW_MIN_FACTOR


def test_the_ground_depth_moving_about_is_not_a_snowfall() -> None:
    """The service's depth wanders by a centimetre from hour to hour; read as falls, it buried the panels anew."""
    n = 10 * DAY
    depth = [0.0] + [0.01 + 0.015 * (i % 2) for i in range(n)]
    assert set(snow_factors([0.0] * (n + 1), depth, [-5.0] * (n + 1), [0.0] * (n + 1), 45.0)) == {1.0}


def test_a_bare_ground_clears_even_a_flat_panel() -> None:
    assert snow_factors([5.0, 0.0, 0.0], [0.05, 0.05, 0.0], [-5.0] * 3, [0.0] * 3, 0.0)[-1] == 1.0


def test_a_series_that_begins_on_white_ground_begins_covered() -> None:
    factors = snow_factors([0.0] * (4 * DAY), [0.1] * (4 * DAY), [3.0] * (4 * DAY), [0.0] * (4 * DAY), 45.0)
    assert factors[0] < 0.2 and factors[-1] == 1.0


def test_missing_values_do_not_invent_a_thaw() -> None:
    nothing = [None] * 12
    assert snow_factors([5.0] + nothing, [0.05] + nothing, [None] * 13, nothing + [None], 45.0)[-1] == SNOW_MIN_FACTOR
    assert snow_factors([], [0.0] * 3, [1.0] * 3, [0.0] * 3, 45.0) == [1.0] * 3
    assert snow_factors([math.nan] * 3, [0.0] * 3, [1.0] * 3, [0.0] * 3, 45.0) == [1.0] * 3


# --- through the forecast and the learners --------------------------------------------------------

NOON = datetime(2026, 12, 2, 11, tzinfo=timezone.utc)


def _weather(hours: int = 5 * DAY) -> WeatherSeries:
    """One heavy fall, then mild days over a ground that stays white."""
    start = NOON - timedelta(hours=hours - 2)
    return WeatherSeries(
        times=[start + timedelta(hours=i) for i in range(hours)],
        cloud=[10.0] * hours,
        shortwave=[300.0] * hours,
        direct=[200.0] * hours,
        diffuse=[100.0] * hours,
        temp=[0.1] * hours,
        wind=[5.0] * hours,
        snow=[0.0] + [0.08] * (hours - 1),
        snowfall=[0.0, 8.0] + [0.0] * (hours - 2),
    )


def _layout(*tilts: float) -> PvLayout:
    n = len(tilts)
    return PvLayout([PanelOrientation(t, 180.0) for t in tilts], [1.0 / n] * n, [None] * n, 10.0)


def test_each_array_carries_its_own_snow() -> None:
    weather = _weather()
    steep, flat = layout_snow_factors(weather, _layout(45.0, 5.0))
    assert steep[-1] == 1.0 and flat[-1] < 0.7

    def noon(layout: PvLayout) -> float:
        return build_forecast_series(weather, layout, 47.0, 15.4, start=NOON, end=NOON + timedelta(minutes=15))[0].pv_w

    bare = WeatherSeries(**{**weather.__dict__, "snow": [0.0] * len(weather.times), "snowfall": []})
    clear = build_forecast_series(bare, _layout(45.0), 47.0, 15.4, start=NOON, end=NOON + timedelta(minutes=15))[0]
    assert noon(_layout(45.0)) == clear.pv_w  # four days on, a white ground costs a 45 degree roof nothing
    assert noon(_layout(5.0)) < noon(_layout(45.0, 5.0)) < noon(_layout(45.0))


def test_the_learners_leave_the_snowy_hours_out() -> None:
    weather = _weather()
    layout = _layout(45.0)
    snowy = snowy_hours(weather, layout)
    assert snowy[1] and not snowy[-1]
    buckets = [
        ProductionBucket(t.timestamp() * 1000.0, (t + timedelta(hours=1)).timestamp() * 1000.0, 1.0)
        for t in weather.times
        if 9 <= t.hour <= 12
    ]
    kept = build_library(buckets, weather, 47.0, 15.4, layout)
    expected = sum(1 for t, s in zip(weather.times, snowy) if 9 <= t.hour <= 12 and not s)
    assert 0 < len(kept) == expected < len(buckets)
