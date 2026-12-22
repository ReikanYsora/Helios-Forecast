"""When an installation asks for weather and how much of it, without Home Assistant or a network."""

from collections import Counter
from datetime import datetime, timedelta, timezone

from custom_components.helios_forecast.refresh import OVERLAP_DAYS, past_days_needed, refresh_phase


def test_the_user_base_is_spread_over_the_whole_hour() -> None:
    """The defect this answers: every installation asking in the same second (#78, #106)."""
    entries = 5000
    minutes: Counter = Counter()
    for i in range(entries):
        minute, second = refresh_phase(f"entry-{i}")
        assert 1 <= minute <= 30 and 0 <= second < 60
        minutes[minute] += 1
        minutes[(minute + 30) % 60] += 1  # the half-hourly refresh that follows
    assert len(minutes) == 60
    assert max(minutes.values()) < 2 * (2 * entries / 60)


def test_the_phase_does_not_move_across_restarts() -> None:
    assert refresh_phase("abc") == refresh_phase("abc")
    assert refresh_phase("abc") != refresh_phase("abd")


def test_past_days_cover_the_gap_and_never_more_than_the_window() -> None:
    now = datetime(2026, 12, 22, 0, 30, tzinfo=timezone.utc)
    assert past_days_needed(None, now, 60) == 60
    assert past_days_needed(now, now, 60) == OVERLAP_DAYS
    assert past_days_needed(now - timedelta(hours=1), now, 60) == OVERLAP_DAYS + 1  # the UTC day turned
    assert past_days_needed(now - timedelta(days=10), now, 60) == OVERLAP_DAYS + 10
    assert past_days_needed(now - timedelta(days=400), now, 60) == 60
    assert past_days_needed(now + timedelta(days=7), now, 60) == OVERLAP_DAYS  # a clock that went back


def test_the_utc_day_counts_whatever_the_local_one_says() -> None:
    west = timezone(timedelta(hours=-8))
    now = datetime(2026, 12, 21, 17, 0, tzinfo=west)  # 01:00 UTC on the 22nd
    assert past_days_needed(datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc), now, 60) == OVERLAP_DAYS + 1
