"""The installation's limits, applied to the forecast."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from custom_components.helios_forecast.battery import Step
from custom_components.helios_forecast.forecast import ForecastPoint
from custom_components.helios_forecast.limits import hold_to_measured, hold_to_room, lost_w, window_from_schedule
from custom_components.helios_forecast.solar.residual import ProductionBucket

_T0 = datetime(2026, 6, 20, 12, tzinfo=timezone.utc)


def _points(*watts: float) -> list[ForecastPoint]:
    return [
        ForecastPoint(t=_T0 + timedelta(minutes=15 * i), pv_w=w, pv_raw_w=w * 2, pv_p10=w / 2, pv_p90=w * 1.5)
        for i, w in enumerate(watts)
    ]


def test_the_forecast_and_its_band_are_held_under_the_room_and_the_loss_is_kept() -> None:
    points = _points(1000.0, 3000.0, 3000.0)
    steps = [Step(t=p.t, soc=100.0, room_w=2000.0) for p in points[:2]]
    low, held, beyond = hold_to_room(points, steps, _T0)
    assert (low.pv_w, low.pv_p90, lost_w(low)) == (1000.0, 1500.0, 0.0)
    assert (held.pv_w, held.pv_p10, held.pv_p90, held.pv_potential_w) == (2000.0, 1500.0, 2000.0, 3000.0)
    assert lost_w(held) == 1000.0
    assert beyond == points[2] and lost_w(beyond) == 0.0  # past the walk, nothing is known
    assert held.pv_raw_w == 6000.0  # the physics stay the physics


def test_an_hour_gone_by_is_held_to_what_was_measured_only_when_it_was_held_back() -> None:
    points = _points(*[3000.0] * 8)
    start = _T0.timestamp() * 1000.0
    hours = [
        ProductionBucket(start, start + 3.6e6, 0.8, curtailed=True),
        ProductionBucket(start + 3.6e6, start + 7.2e6, 0.8),
    ]
    assert [p.pv_w for p in hold_to_measured(points, hours)] == [800.0] * 4 + [3000.0] * 4


def test_a_schedule_helper_reads_as_a_window() -> None:
    week = {
        "monday": [{"from": "11:00:00", "to": "14:00:00"}, {"from": time(22), "to": time(0)}],
        "tuesday": [{"from": "00:00:00", "to": "24:00:00"}],
        "sunday": [],
    }
    inside = window_from_schedule(week)
    assert inside is not None
    monday = datetime(2026, 6, 22)
    assert [inside(monday.replace(hour=h)) for h in (10, 11, 13, 14, 21, 23)] == [False, True, True, False, False, True]
    assert inside(monday + timedelta(days=1, hours=23, minutes=59)) and not inside(monday + timedelta(days=2))
    assert window_from_schedule({}) is None and window_from_schedule({"monday": [{"from": "x", "to": "y"}]}) is None


def test_the_quarter_of_an_hour_in_progress_is_held_too() -> None:
    """Found in review: it began before the walk did, and it is the one every "now" reads."""
    points = _points(3000.0, 3000.0, 3000.0, 3000.0)
    steps = [Step(t=p.t, soc=100.0, room_w=400.0) for p in points[2:]]

    def held(minutes: int) -> list[float]:
        return [p.pv_w for p in hold_to_room(points, steps, _T0 + timedelta(minutes=minutes))]

    assert held(22) == [3000.0, 400.0, 400.0, 400.0]  # the second quarter is under way
    assert held(30) == [3000.0, 3000.0, 400.0, 400.0]  # the third one just began, and the walk with it
