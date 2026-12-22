"""The physics and the learned forecast, both against the meter (#109)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.helios_forecast import gain
from custom_components.helios_forecast.solar.residual import ProductionBucket

_PARIS = ZoneInfo("Europe/Paris")
_NOW = datetime(2026, 6, 20, 12, tzinfo=timezone.utc)
_TODAY = _NOW.date()


def _pairs(*rows: tuple[float, float], installation: str = "roof") -> dict:
    return {
        _TODAY - timedelta(days=i + 1): gain.Pair("then", raw, learned, installation)
        for i, (raw, learned) in enumerate(rows)
    }


def _actual(*kwh: float) -> dict:
    return {_TODAY - timedelta(days=i + 1): value for i, value in enumerate(kwh)}


def test_a_pair_is_written_once_and_survives_the_store() -> None:
    pairs: dict = {}
    tomorrow = _TODAY + timedelta(days=1)
    assert gain.record(pairs, tomorrow, 12.0, 9.0, _NOW, "roof")
    assert not gain.record(pairs, tomorrow, 1.0, 1.0, _NOW + timedelta(hours=1), "roof")
    assert not gain.record(pairs, tomorrow + timedelta(days=1), float("nan"), 1.0, _NOW, "roof")
    assert gain.load(gain.dump(pairs)) == pairs == {tomorrow: gain.Pair(_NOW.isoformat(), 12.0, 9.0, "roof")}
    # A store of the reliability index, or a damaged one, holds no pair.
    assert gain.load({"days": {"2026-06-20": 4.2, "x": {}}}) == gain.load(None) == {}
    later = _NOW + timedelta(days=gain.KEEP_DAYS + 2)
    gain.record(pairs, later.date(), 1.0, 1.0, later, "roof")
    assert list(pairs) == [later.date()]


def test_a_closer_forecast_is_a_gain_a_further_one_a_loss_and_equals_a_tie() -> None:
    got = gain.compare(_pairs((12, 10), (10, 13), (8, 8)), _actual(10, 10, 9), _TODAY, "roof")
    assert (got["valid_days"], got["raw_mae_kwh"], got["learned_mae_kwh"]) == (3, 1.0, 1.333)
    assert (got["gain_kwh_per_day"], got["improvement_pct"]) == (-0.333, -33.3)
    assert (got["days_improved"], got["days_worsened"], got["days_unchanged"]) == (1, 1, 1)


def test_only_completed_days_of_this_installation_count() -> None:
    pairs = {**_pairs((12, 10)), _TODAY: gain.Pair("then", 1, 1, "roof")}
    pairs[_TODAY - timedelta(days=2)] = gain.Pair("then", 1, 1, "roof before the garage")
    pairs[_TODAY - timedelta(days=40)] = gain.Pair("then", 1, 1, "roof")
    actual = {day: 10.0 for day in pairs}
    assert gain.compare(pairs, actual, _TODAY, "roof")["valid_days"] == 1
    assert gain.compare(pairs, {}, _TODAY, "roof") == {"period_days": 30, "valid_days": 0, "status": "unavailable"}


def test_a_perfect_physics_leaves_no_percentage() -> None:
    got = gain.compare(_pairs((10, 11)), _actual(10), _TODAY, "roof")
    assert (got["raw_mae_kwh"], got["learned_mae_kwh"], got["improvement_pct"]) == (0.0, 1.0, None)


def _day(day: date, *, without: tuple[int, ...] = (), held: tuple[int, ...] = (), kwh: float = 1.0) -> list:
    start = datetime(day.year, day.month, day.day, tzinfo=_PARIS).timestamp()
    after = day + timedelta(days=1)
    end = datetime(after.year, after.month, after.day, tzinfo=_PARIS).timestamp()
    out = []
    for i in range(int(end - start) // 3600):
        ms = (start + 3600 * i) * 1000.0
        hour = datetime.fromtimestamp(ms / 1000.0, _PARIS).hour
        if hour not in without:
            out.append(ProductionBucket(ms, ms + 3.6e6, kwh, curtailed=hour in held))
    return out


def test_a_day_counts_when_the_meter_reported_all_of_its_light() -> None:
    whole, dark, hole, held = (date(2026, 6, d) for d in (10, 11, 12, 13))
    production = [
        *_day(whole, without=(0, 1, 2, 3)),  # an inverter asleep at night
        *_day(dark, kwh=0.0),  # nothing made, and the meter says so
        *_day(hole, without=(13,)),
        *_day(held, held=(14,)),
    ]
    assert gain.complete_days(production, _PARIS, 48.85, 2.35) == {whole: 20.0, dark: 0.0}


def test_the_days_the_clocks_change_are_whole_too() -> None:
    spring, autumn = date(2026, 3, 29), date(2026, 10, 25)
    got = gain.complete_days([*_day(spring), *_day(autumn)], _PARIS, 48.85, 2.35)
    assert got == {spring: 23.0, autumn: 25.0}
