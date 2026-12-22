"""When an installation asks Open-Meteo for weather, and how much of it.

Every installation runs this code, so any fixed moment here is a moment the whole user base shares, and
any request larger than it needs to be is multiplied by the same number. Both are decided in this
module, which imports nothing from Home Assistant.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

# A forecast in hand is served as it is until it is this old. The models behind it publish a new run
# every hour at the most, so the half-hourly refresh between two fetches would download the same answer.
# Short of a full hour, so that the hourly refresh always fetches.
WEATHER_MAX_AGE = timedelta(minutes=50)
# How far a fetch reaches back past what is already held. The service publishes a past hour with a
# delay and may still revise it, so the hours before the last fetch are asked for again.
OVERLAP_DAYS = 2
# The series in hand, read back from disk or not, may stand in for a failed fetch only while it is this
# recent. Older than that it still spares the history, but a forecast must come from the service.
REUSE_MAX_AGE = timedelta(hours=24)


def refresh_phase(entry_id: str) -> tuple[int, int]:
    """The (minute, second) of the hour this entry refreshes at, stable across restarts.

    Between HH:01:00 and HH:30:59: late enough that the hour has rolled over, early enough that the hour
    just elapsed is archived within the half hour. The next refresh follows thirty minutes later, so
    the two of them together spread the user base over the whole hour.
    """
    phase = int.from_bytes(hashlib.sha256(entry_id.encode()).digest()[:8], "big") % 1800
    return 1 + phase // 60, phase % 60


def past_days_needed(held_until: datetime | None, now: datetime, full: int) -> int:
    """How many past days to ask for, given the instant up to which the past is already known.

    The service counts in whole UTC days, so this does too. ``full`` when nothing is held, or when what
    is held is so old that the gap is as wide as the whole window.
    """
    if held_until is None:
        return full
    gap = (now.astimezone(timezone.utc).date() - held_until.astimezone(timezone.utc).date()).days
    return min(full, max(0, gap) + OVERLAP_DAYS)
