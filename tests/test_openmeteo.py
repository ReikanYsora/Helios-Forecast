"""Tests for the Open-Meteo client.

Pure URL construction + payload parsing, no network. The request mirrors the
card's: same model selection (pick_models_for_location, median-fused), the three
cloud layers fused into one weighted cover, and the instant irradiance variables.
Runnable with ``python3 tests/test_openmeteo.py`` or under pytest.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import custom_components.helios_forecast.openmeteo as om  # noqa: E402
from custom_components.helios_forecast.openmeteo import (  # noqa: E402
    build_weather_url,
    cloud_effective,
    fetch_weather,
    parse_cloud_spread,
    parse_times,
    parse_weather,
    pick_models_for_location,
)

_BASE = "https://api.open-meteo.com/v1/forecast"


def test_pick_models_for_location() -> None:
    # A regional high-res model paired with a global one, matching the card's picker.
    assert pick_models_for_location(48.8566, 2.3522) == ["meteofrance_seamless", "ecmwf_ifs025"]  # Paris
    assert pick_models_for_location(40.0, 140.0) == ["jma_seamless", "ecmwf_ifs025"]  # Japan
    assert pick_models_for_location(0.0, -30.0) == ["ecmwf_ifs025", "gfs_seamless"]  # open ocean fallback


def test_a_country_inside_another_box_keeps_its_own_model_to_its_own_edge() -> None:
    """Korea's box sits entirely inside Japan's. Ranked on centrality alone, the vast box around it
    wins wherever the small one is near its own edge, which is most of a small country: Jeju, on the
    southern edge, was forecast from the Japanese model."""
    for lat, lon in ((33.50, 126.53), (33.25, 126.56), (37.57, 126.98), (35.18, 129.08)):
        assert pick_models_for_location(lat, lon)[0] == "kma_seamless"
    # And the enclosing box still answers for the country it belongs to.
    for lat, lon in ((33.59, 130.40), (34.39, 132.46), (35.68, 139.69)):
        assert pick_models_for_location(lat, lon)[0] == "jma_seamless"


def test_pick_models_resolves_overlapping_boxes() -> None:
    # Korea's box sits entirely inside Japan's; the enclosed box still wins.
    assert pick_models_for_location(37.5665, 126.9780) == ["kma_seamless", "ecmwf_ifs025"]  # Seoul
    # Border overlaps resolve to whichever box the point sits most centrally inside.
    assert pick_models_for_location(50.9, -1.4) == ["ukmo_seamless", "ecmwf_ifs025"]  # Southampton
    assert pick_models_for_location(50.94, 6.96) == ["dwd_icon_seamless", "ecmwf_ifs025"]  # Cologne
    assert pick_models_for_location(47.24, 6.02) == ["meteofrance_seamless", "ecmwf_ifs025"]  # Besançon


def test_weather_url_uses_picker_and_layers() -> None:
    # Values request: pick_models_for_location median, cloud layers, instant irradiance (matches the card).
    got = build_weather_url(48.8566, 2.3522, past_days=0, forecast_days=7)
    assert got == (
        f"{_BASE}?latitude=48.8566&longitude=2.3522"
        "&hourly=cloud_cover_low,cloud_cover_mid,cloud_cover_high,"
        "shortwave_radiation_instant,direct_radiation_instant,diffuse_radiation_instant,"
        "temperature_2m,wind_speed_10m,snow_depth,snowfall"
        "&models=meteofrance_seamless,ecmwf_ifs025"
        "&past_days=0&forecast_days=7&timezone=UTC"
    )


def test_weather_url_ensemble_is_cloud_only_over_the_wide_set() -> None:
    got = build_weather_url(48.8566, 2.3522, past_days=0, forecast_days=7, ensemble=True)
    assert (
        "&hourly=cloud_cover&models=ecmwf_ifs025,gfs_seamless,icon_seamless,gem_seamless,meteofrance_seamless"
    ) in got


def test_parse_weather_fuses_models_and_weights_layers() -> None:
    # Two models per layer; each layer is median-fused, then combined into the weighted cover
    # (low + 0.6*mid + 0.2*high). Hour 0 exercises the weighting, hour 1 is low-only.
    payload = {
        "hourly": {
            "time": ["2026-06-11T00:00", "2026-06-11T01:00"],
            "cloud_cover_low_ecmwf_ifs025": [10, 80],
            "cloud_cover_low_gfs_seamless": [30, 100],  # median 20, 90
            "cloud_cover_mid_ecmwf_ifs025": [40, 0],
            "cloud_cover_mid_gfs_seamless": [40, 0],  # median 40, 0
            "cloud_cover_high_ecmwf_ifs025": [50, 0],
            "cloud_cover_high_gfs_seamless": [50, 0],  # median 50, 0
            "shortwave_radiation_instant_ecmwf_ifs025": [0, 100],
            "shortwave_radiation_instant_gfs_seamless": [0, 200],
        }
    }
    w = parse_weather(payload)
    assert w is not None
    assert w.cloud == [54.0, 90.0]  # 20 + 0.6*40 + 0.2*50 = 54 ; 90 + 0 + 0 = 90
    assert w.shortwave == [0.0, 150.0]
    assert w.cloud_spread == [None, None]  # unanswered until the ensemble call overlays a real spread


def test_cloud_effective_weights_and_clamps() -> None:
    # Plain weighted blend, well inside [0, 100].
    assert cloud_effective(20.0, 40.0, 50.0) == 54.0  # 20 + 0.6*40 + 0.2*50
    # Missing layers (None) count as clear, matching the docstring.
    assert cloud_effective(None, None, None) == 0.0
    assert cloud_effective(50.0, None, None) == 50.0
    # Out-of-range inputs are clamped to [0, 100] before weighting.
    assert cloud_effective(-10.0, 40.0, 50.0) == 34.0  # low clamped to 0
    assert cloud_effective(150.0, 0.0, 0.0) == 100.0  # low clamped to 100
    # The weighted sum itself is capped at 100 even if every layer is saturated.
    assert cloud_effective(100.0, 100.0, 100.0) == 100.0


def test_get_json_returns_none_on_timeout() -> None:
    # A stalled connection must not hang the refresh: _get_json degrades to None instead of raising.
    class _HangingResp:
        async def __aenter__(self):
            await asyncio.sleep(1.0)
            return self

        async def __aexit__(self, *exc):
            return False

    class _HangingSession:
        def get(self, url):
            return _HangingResp()

    original_timeout = om._REQUEST_TIMEOUT_S
    om._REQUEST_TIMEOUT_S = 0.01
    try:
        result = asyncio.run(om._get_json(_HangingSession(), "https://example.invalid"))
    finally:
        om._REQUEST_TIMEOUT_S = original_timeout
    assert result is None


def test_get_json_returns_none_on_malformed_body() -> None:
    # A 200 response with a non-JSON content-type (aiohttp raises ContentTypeError) must not raise
    # out of _get_json: it degrades to None like a non-200 or a timeout, so the retry loop recovers.
    class _BadContentTypeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self):
            raise om.ContentTypeError(None, ())

    class _BadContentTypeSession:
        def get(self, url):
            return _BadContentTypeResp()

    result = asyncio.run(om._get_json(_BadContentTypeSession(), "https://example.invalid"))
    assert result is None


def test_get_json_returns_none_on_invalid_json() -> None:
    # A 200 response with a truncated/malformed JSON body (json.JSONDecodeError, a ValueError) must
    # also degrade to None rather than raise.
    class _BadJsonResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    class _BadJsonSession:
        def get(self, url):
            return _BadJsonResp()

    result = asyncio.run(om._get_json(_BadJsonSession(), "https://example.invalid"))
    assert result is None


def test_fetch_parsed_retries_after_malformed_body() -> None:
    # A malformed-but-200 first attempt must not escape _get_json as an uncaught exception: the
    # retry loop in _fetch_parsed keeps running and recovers on the next, good attempt.
    monkeypatch_delays()

    class _BadThenGoodResp:
        def __init__(self, raise_bad):
            self._raise_bad = raise_bad
            self.status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self):
            if self._raise_bad:
                raise ValueError("bad json")
            return _GOOD_WEATHER

    class _Session:
        def __init__(self):
            self.calls = 0

        def get(self, url):
            self.calls += 1
            return _BadThenGoodResp(raise_bad=self.calls == 1)

    session = _Session()
    result = asyncio.run(om._fetch_parsed(session, "https://example.invalid", parse_weather))
    assert result is not None
    assert session.calls == 2  # first attempt malformed and swallowed, second attempt succeeds


def test_a_payload_carrying_both_cloud_key_families_is_refused() -> None:
    """The aggregate key is a string prefix of the per-layer ones, so a payload with both would be
    read from the wrong arrays. It must be refused, not asserted on: the only caller catches every
    exception, and "no spread this refresh" reads downstream as the models agreeing perfectly."""
    payload = {
        "hourly": {
            "time": ["2026-01-01T00:00"],
            "cloud_cover_member01": [40.0],
            "cloud_cover_low_member01": [10.0],
        }
    }
    assert parse_cloud_spread(payload) is None


def test_parse_cloud_spread() -> None:
    # From an ensemble payload: per-hour stdev of cloud across the models, with its own times.
    payload = {
        "hourly": {
            "time": ["2026-06-11T00:00", "2026-06-11T01:00"],
            "cloud_cover_ecmwf_ifs025": [10, 80],
            "cloud_cover_gfs_seamless": [30, 80],
        }
    }
    res = parse_cloud_spread(payload)
    assert res is not None
    times, spread = res
    assert len(times) == 2
    assert spread[0] > 0  # models disagree at hour 0
    assert spread[1] == 0.0  # models agree at hour 1
    assert parse_cloud_spread({"hourly": {"time": [], "cloud_cover": []}}) is None


def test_parse_times_are_utc() -> None:
    times = parse_times(["2026-06-11T00:00", "2026-06-11T12:00"])
    assert times[0] == datetime(2026, 6, 11, 0, tzinfo=timezone.utc)
    assert times[1] == datetime(2026, 6, 11, 12, tzinfo=timezone.utc)


def test_parse_weather_maps_all_series() -> None:
    # Single-model response (bare keys): the weighted cover from the layers, instant irradiance passed through.
    payload = {
        "hourly": {
            "time": ["2026-06-11T00:00", "2026-06-11T01:00"],
            "cloud_cover_low": [10, 20],
            "cloud_cover_mid": [0, 0],
            "cloud_cover_high": [0, 0],
            "shortwave_radiation_instant": [0, 5],
            "direct_radiation_instant": [0, 3],
            "diffuse_radiation_instant": [0, 2],
            "temperature_2m": [12.0, 11.5],
            "wind_speed_10m": [8.0, 9.0],
            "snow_depth": [0.0, 0.0],
        }
    }
    w = parse_weather(payload)
    assert w is not None
    assert len(w.times) == 2
    assert w.cloud == [10.0, 20.0]  # low only, mid/high clear
    assert w.shortwave == [0, 5]
    assert w.direct == [0, 3]
    assert w.diffuse == [0, 2]
    assert w.temp == [12.0, 11.5]
    assert w.wind == [8.0, 9.0]
    assert w.snow == [0.0, 0.0]


def test_parse_weather_none_when_empty() -> None:
    assert parse_weather({}) is None
    assert parse_weather({"hourly": {"time": [], "cloud_cover_low": []}}) is None
    assert parse_weather({"hourly": {"time": ["2026-06-11T00:00"], "cloud_cover_low": []}}) is None


_GOOD_WEATHER = {
    "hourly": {
        "time": ["2026-06-11T10:00", "2026-06-11T11:00"],
        "cloud_cover_low": [50.0, 60.0],
        "shortwave_radiation_instant": [100.0, 200.0],
        "direct_radiation_instant": [10.0, 20.0],
        "diffuse_radiation_instant": [5.0, 6.0],
        "temperature_2m": [15.0, 16.0],
        "wind_speed_10m": [3.0, 4.0],
        "snow_depth": [0.0, 0.0],
    }
}


class _FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload


def _is_ensemble_url(url: str) -> bool:
    return "&hourly=cloud_cover&" in url


def monkeypatch_delays() -> None:
    """Do not actually wait between retries."""
    om._RETRY_DELAYS_S = ((0.0, 0.0), (0.0, 0.0))


class _FakeSession:
    """Serves two independent scripted response queues, one per request family (values vs.
    ensemble), routed by URL rather than by call order - fetch_weather now fires both concurrently,
    so the two families' calls can interleave in either order."""

    def __init__(self, values_responses, ensemble_responses=()):
        self._values = list(values_responses)
        self._ensemble = list(ensemble_responses)
        self.values_calls = 0
        self.ensemble_calls = 0

    @property
    def calls(self):
        return self.values_calls + self.ensemble_calls

    def get(self, url):
        if _is_ensemble_url(url):
            self.ensemble_calls += 1
            return self._ensemble.pop(0)
        self.values_calls += 1
        return self._values.pop(0)


_ENSEMBLE_SPREAD = {
    "hourly": {
        "time": ["2026-06-11T10:00", "2026-06-11T11:00"],
        "cloud_cover_ecmwf_ifs025": [40.0, 60.0],
        "cloud_cover_gfs_seamless": [60.0, 60.0],
    }
}


def test_fetch_weather_values_with_ensemble_spread() -> None:
    monkeypatch_delays()
    # Values call: empty, non-200, then good (the third try wins). Then the ensemble call overlays
    # the cross-model cloud spread onto the values.
    session = _FakeSession(
        values_responses=[
            _FakeResp(200, {"hourly": {}}),
            _FakeResp(429, None),
            _FakeResp(200, _GOOD_WEATHER),
        ],
        ensemble_responses=[_FakeResp(200, _ENSEMBLE_SPREAD)],
    )
    result = asyncio.run(fetch_weather(session, 1.0, 2.0))
    assert result is not None
    assert result.cloud == [50.0, 60.0]  # weighted cover, low-only here
    assert result.cloud_spread == [10.0, 0.0]  # stdev([40,60])=10 then stdev([60,60])=0, overlaid from the ensemble
    assert session.calls == 4  # 3 values tries + 1 ensemble


def test_fetch_weather_ensemble_failure_leaves_the_spread_unanswered() -> None:
    monkeypatch_delays()
    # Values succeed on the first try; the ensemble call fails every retry. The series still returns
    # rather than failing the refresh (best effort), with no spread rather than a spread of zero:
    # zero is what every model agreeing exactly looks like, and the reliability index reads it so.
    session = _FakeSession(
        values_responses=[_FakeResp(200, _GOOD_WEATHER)],
        ensemble_responses=[_FakeResp(500, None), _FakeResp(500, None), _FakeResp(500, None)],
    )
    result = asyncio.run(fetch_weather(session, 1.0, 2.0))
    assert result is not None
    assert result.cloud == [50.0, 60.0]
    assert result.cloud_spread == [None, None]  # no ensemble spread available this refresh
    assert session.calls == 4  # 1 values + 3 ensemble tries


def test_fetch_weather_none_after_exhausting_retries() -> None:
    monkeypatch_delays()
    # Values fail every retry. The two calls now run concurrently (see the dedicated concurrency
    # test below), so the ensemble call is also attempted here even though its result is discarded.
    session = _FakeSession(
        values_responses=[_FakeResp(500, None), _FakeResp(500, None), _FakeResp(500, None)],
        ensemble_responses=[_FakeResp(500, None), _FakeResp(500, None), _FakeResp(500, None)],
    )
    result = asyncio.run(fetch_weather(session, 1.0, 2.0))
    assert result is None
    assert session.values_calls == 3  # values call capped at _RETRY_ATTEMPTS
    assert session.ensemble_calls == 3


def test_fetch_weather_runs_values_and_ensemble_concurrently() -> None:
    # Both requests hit independent endpoints. Each response only unblocks once both requests have
    # started, so this deadlocks (and the wait_for below times out) if fetch_weather awaited them
    # one after another instead of concurrently.
    class _Gate:
        def __init__(self):
            self._arrivals = 0
            self._both_arrived = asyncio.Event()

        async def arrive(self):
            self._arrivals += 1
            if self._arrivals >= 2:
                self._both_arrived.set()
            await asyncio.wait_for(self._both_arrived.wait(), timeout=0.3)

    class _GatedResp:
        def __init__(self, gate, payload):
            self._gate = gate
            self._payload = payload
            self.status = 200

        async def __aenter__(self):
            await self._gate.arrive()
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self):
            return self._payload

    class _GatedSession:
        def __init__(self, gate):
            self._gate = gate

        def get(self, url):
            payload = _ENSEMBLE_SPREAD if _is_ensemble_url(url) else _GOOD_WEATHER
            return _GatedResp(self._gate, payload)

    result = asyncio.run(fetch_weather(_GatedSession(_Gate()), 1.0, 2.0))
    assert result is not None
    assert result.cloud == [50.0, 60.0]
    assert result.cloud_spread == [10.0, 0.0]


def _series(first: datetime, hours: int, value: float) -> om.WeatherSeries:
    columns = {name: [value] * hours for name in om._SERIES_FIELDS}
    return om.WeatherSeries(times=[first + timedelta(hours=i) for i in range(hours)], **columns)


_DAY0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def test_merge_keeps_the_held_past_and_lets_the_fresh_answer_win() -> None:
    held = _series(_DAY0, 24 * 10, 1.0)
    fresh = _series(_DAY0 + timedelta(days=8), 24 * 5, 2.0)
    fresh.temp[0] = None  # a blank in the fresh answer is an answer: the held value was only a forecast

    merged = om.merge_weather(held, fresh, _DAY0 + timedelta(days=1))

    assert merged.times[0] == _DAY0 + timedelta(days=1)
    assert merged.times[-1] == fresh.times[-1]
    assert om.is_continuous(merged)
    assert merged.cloud == [1.0] * (24 * 7) + [2.0] * (24 * 5)
    assert merged.temp[24 * 7] is None


def test_merge_returns_the_fresh_answer_untouched_when_it_covers_everything() -> None:
    fresh = _series(_DAY0, 48, 2.0)
    assert om.merge_weather(None, fresh, _DAY0 - timedelta(days=60)) is fresh
    assert om.merge_weather(_series(_DAY0, 24, 1.0), fresh, _DAY0) is fresh


def test_a_hole_between_held_and_fresh_is_seen() -> None:
    merged = om.merge_weather(_series(_DAY0, 24, 1.0), _series(_DAY0 + timedelta(days=3), 24, 2.0), _DAY0)
    assert not om.is_continuous(merged)


def test_a_series_survives_json_and_nonsense_does_not() -> None:
    series = _series(_DAY0, 30, 1.5)
    series.cloud_spread[3] = None
    assert om.series_from_dict(json.loads(json.dumps(om.series_to_dict(series)))) == series
    good = om.series_to_dict(series)
    for bad in (
        {},
        {**good, "start": "yesterday"},
        {**good, "start": "2026-12-01T00:00"},
        {**good, "wind": [1.0]},
        {**good, "snow": None},
    ):
        assert om.series_from_dict(bad) is None


def test_only_the_full_history_gets_the_long_timeout() -> None:
    seen: list = []

    async def _spy(_session, _url, timeout_s=None):
        seen.append(timeout_s)

    original, om._get_json = om._get_json, _spy
    monkeypatch_delays()
    try:
        asyncio.run(fetch_weather(object(), 1.0, 2.0, past_days=60))
        assert seen == [om._HISTORY_TIMEOUT_S] * (2 * om._HISTORY_ATTEMPTS)
        seen.clear()
        asyncio.run(fetch_weather(object(), 1.0, 2.0, past_days=2))
        assert seen == [om._REQUEST_TIMEOUT_S] * (2 * om._RETRY_ATTEMPTS)
    finally:
        om._get_json = original


def test_retries_wait_a_random_while_and_longer_the_second_time() -> None:
    waits: list = []

    async def _sleep(seconds):
        waits.append(seconds)

    async def _nothing(*_args):
        return None

    sleep, get_json, delays = om.asyncio.sleep, om._get_json, om._RETRY_DELAYS_S
    om.asyncio.sleep, om._get_json, om._RETRY_DELAYS_S = _sleep, _nothing, ((6.0, 12.0), (16.0, 24.0))
    try:
        for _ in range(20):
            asyncio.run(om._fetch_parsed(object(), "https://example.invalid", lambda data: data))
    finally:
        om.asyncio.sleep, om._get_json, om._RETRY_DELAYS_S = sleep, get_json, delays
    assert len(waits) == 40  # three attempts, two waits
    assert all(6.0 <= w <= 12.0 for w in waits[::2]) and all(16.0 <= w <= 24.0 for w in waits[1::2])
    assert len(set(waits)) > 30


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("all openmeteo tests passed")
