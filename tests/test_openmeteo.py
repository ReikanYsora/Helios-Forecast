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

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import custom_components.helios_forecast.openmeteo as om  # noqa: E402
from custom_components.helios_forecast.openmeteo import (  # noqa: E402
    WeatherRefusedError,
    WeatherSource,
    _fetch_parsed,
    _without_address,
    build_weather_url,
    cloud_effective,
    fetch_weather,
    parse_light,
    parse_times,
    parse_weather,
    pick_models_for_location,
    weather_source,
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
    # Everything but the light: pick_models_for_location median, cloud layers.
    got = build_weather_url(48.8566, 2.3522, past_days=0, forecast_days=7)
    assert got == (
        f"{_BASE}?latitude=48.8566&longitude=2.3522"
        "&hourly=cloud_cover_low,cloud_cover_mid,cloud_cover_high,"
        "temperature_2m,wind_speed_10m,snow_depth,snowfall"
        "&models=meteofrance_seamless,ecmwf_ifs025"
        "&past_days=0&forecast_days=7&timezone=UTC"
    )


def test_the_light_comes_from_four_services_and_the_two_requests_weigh_no_more_than_before() -> None:
    light = build_weather_url(48.8566, 2.3522, light=True)
    assert "&hourly=shortwave_radiation_instant,diffuse_radiation_instant,cloud_cover&" in light
    assert "&models=ecmwf_ifs025,icon_seamless,gem_seamless,ukmo_seamless&" in light

    def tenths(url: str) -> float:
        """The service counts a call as one per ten series, and never less than one."""
        query = dict(part.split("=") for part in url.split("?")[1].split("&"))
        return max(1.0, len(query["hourly"].split(",")) * len(query["models"].split(",")) / 10.0)

    before = 10 * 2 / 10.0 + 1.0  # ten fields over two models, and one field over five
    assert tenths(light) + tenths(build_weather_url(48.8566, 2.3522)) <= before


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
        }
    }
    w = parse_weather(payload)
    assert w is not None
    assert w.cloud == [54.0, 90.0]  # 20 + 0.6*40 + 0.2*50 = 54 ; 90 + 0 + 0 = 90
    assert w.cloud_spread == [None, None]  # the other request's to say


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


def test_the_light_is_the_mean_of_the_models_that_answered() -> None:
    light = parse_light(
        {
            "hourly": {
                "time": ["2026-06-11T10:00", "2026-06-11T11:00", "2026-06-11T12:00", "2026-06-11T13:00"],
                "shortwave_radiation_instant_ecmwf_ifs025": [400.0, 500.0, 600.0, None],
                "shortwave_radiation_instant_icon_seamless": [200.0, 100.0, None, None],
                "diffuse_radiation_instant_ecmwf_ifs025": [100.0, 100.0, 50.0, None],
                "diffuse_radiation_instant_icon_seamless": [140.0, None, 80.0, None],
                "cloud_cover_ecmwf_ifs025": [40.0, 60.0, 10.0, None],
                "cloud_cover_icon_seamless": [60.0, 60.0, None, None],
            }
        }
    )
    assert light is not None
    # At 11 and 12 the second model gives one figure of the two: a total of one sky and the diffuse of another.
    assert light.shortwave == [300.0, 500.0, 600.0, None]
    assert light.diffuse == [120.0, 100.0, 50.0, None]
    # One model alone does not agree with anybody.
    assert light.cloud_spread == [10.0, 0.0, None, None]


def test_no_light_at_all_is_no_answer() -> None:
    assert parse_light({}) is None
    assert parse_light({"hourly": {"time": ["2026-06-11T10:00"], "shortwave_radiation_instant": [None]}}) is None


def test_parse_times_are_utc() -> None:
    times = parse_times(["2026-06-11T00:00", "2026-06-11T12:00"])
    assert times[0] == datetime(2026, 6, 11, 0, tzinfo=timezone.utc)
    assert times[1] == datetime(2026, 6, 11, 12, tzinfo=timezone.utc)


def test_parse_weather_maps_all_series() -> None:
    # Single-model response (bare keys): the weighted cover from the layers.
    payload = {
        "hourly": {
            "time": ["2026-06-11T00:00", "2026-06-11T01:00"],
            "cloud_cover_low": [10, 20],
            "cloud_cover_mid": [0, 0],
            "cloud_cover_high": [0, 0],
            "temperature_2m": [12.0, 11.5],
            "wind_speed_10m": [8.0, 9.0],
            "snow_depth": [0.0, 0.0],
        }
    }
    w = parse_weather(payload)
    assert w is not None
    assert len(w.times) == 2
    assert w.cloud == [10.0, 20.0]  # low only, mid/high clear
    assert w.shortwave == w.direct == w.diffuse == [None, None]  # the other request's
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


def _is_light_url(url: str) -> bool:
    return "&hourly=shortwave_radiation_instant," in url


def monkeypatch_delays() -> None:
    """Do not actually wait between retries."""
    om._RETRY_DELAYS_S = ((0.0, 0.0), (0.0, 0.0))


class _FakeSession:
    """Serves two independent scripted response queues, one per request, routed by URL rather than by
    call order: both are fired together, so their calls can interleave in either order."""

    def __init__(self, rest_responses, light_responses):
        self._rest = list(rest_responses)
        self._light = list(light_responses)
        self.rest_calls = 0
        self.light_calls = 0

    def get(self, url):
        if _is_light_url(url):
            self.light_calls += 1
            return self._light.pop(0)
        self.rest_calls += 1
        return self._rest.pop(0)


_GOOD_LIGHT = {
    "hourly": {
        "time": ["2026-06-11T10:00", "2026-06-11T11:00"],
        "shortwave_radiation_instant_ecmwf_ifs025": [100.0, 200.0],
        "shortwave_radiation_instant_icon_seamless": [300.0, 400.0],
        "diffuse_radiation_instant_ecmwf_ifs025": [50.0, 60.0],
        "diffuse_radiation_instant_icon_seamless": [70.0, 80.0],
        "cloud_cover_ecmwf_ifs025": [40.0, 60.0],
        "cloud_cover_icon_seamless": [60.0, 60.0],
    }
}


def _refused():
    return [_FakeResp(500, None), _FakeResp(500, None), _FakeResp(500, None)]


def test_fetch_weather_lays_the_light_on_the_rest() -> None:
    monkeypatch_delays()
    # The rest: empty, non-200, then good. The light answers at once.
    session = _FakeSession(
        [_FakeResp(200, {"hourly": {}}), _FakeResp(429, None), _FakeResp(200, _GOOD_WEATHER)],
        [_FakeResp(200, _GOOD_LIGHT)],
    )
    result = asyncio.run(fetch_weather(session, 1.0, 2.0))
    assert result is not None
    assert result.cloud == [50.0, 60.0]  # weighted cover, low-only here
    assert result.shortwave == [200.0, 300.0]
    assert result.diffuse == [60.0, 70.0]
    assert result.direct == [140.0, 230.0]  # what is left of the total
    assert result.cloud_spread == [10.0, 0.0]
    assert (session.rest_calls, session.light_calls) == (3, 1)


def test_fetch_weather_is_none_when_either_half_is_missing() -> None:
    """The caller then stands in with the weather it holds. A forecast without its light would be the clear
    sky dimmed by a cloud cover, published as if nothing had happened."""
    monkeypatch_delays()
    for rest, light in (
        (_refused(), [_FakeResp(200, _GOOD_LIGHT)]),
        ([_FakeResp(200, _GOOD_WEATHER)], _refused()),
        (_refused(), _refused()),
    ):
        session = _FakeSession(rest, light)
        assert asyncio.run(fetch_weather(session, 1.0, 2.0)) is None
        assert max(session.rest_calls, session.light_calls) == 3  # _RETRY_ATTEMPTS


def test_hours_the_light_does_not_reach_have_none() -> None:
    weather, light = parse_weather(_GOOD_WEATHER), om.parse_light(_GOOD_LIGHT)
    assert weather is not None and light is not None
    late = om.Light(light.times[1:], light.shortwave[1:], light.diffuse[1:], light.cloud_spread[1:])
    joined = om.with_light(weather, late)
    assert (joined.shortwave, joined.direct, joined.cloud_spread) == ([None, 300.0], [None, 230.0], [None, 0.0])


def test_fetch_weather_sends_its_two_requests_together() -> None:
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
            payload = _GOOD_LIGHT if _is_light_url(url) else _GOOD_WEATHER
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


# --- another weather source ----------------------------------------------------------------------------


def test_the_public_service_is_asked_as_before_unless_told_otherwise() -> None:
    assert weather_source() == weather_source("", "  ") == WeatherSource()
    assert "apikey" not in build_weather_url(48.0, 2.0) and build_weather_url(48.0, 2.0).startswith(_BASE + "?")


def test_a_plan_or_a_server_of_ones_own() -> None:
    plan = weather_source(None, "abc+/=1")
    url = build_weather_url(48.0, 2.0, source=plan)
    assert url.startswith("https://customer-api.open-meteo.com/v1/forecast?") and url.endswith("&apikey=abc%2B%2F%3D1")
    assert "abc" not in repr(plan)
    for typed in (
        "http://meteo.lan:8080",
        "http://meteo.lan:8080/",
        "http://meteo.lan:8080/v1/forecast",
        " http://meteo.lan:8080/v1/forecast/ ",
    ):
        assert weather_source(typed).url == "http://meteo.lan:8080/v1/forecast"
    assert weather_source("https://relay.example/home-7").url == "https://relay.example/home-7/v1/forecast"


@pytest.mark.parametrize(
    "typed", ["meteo.lan", "ftp://meteo.lan", "https://", "https://x.org/?apikey=1", "file:///etc"]
)
def test_an_address_that_is_not_one_is_refused(typed: str) -> None:
    with pytest.raises(ValueError):
        weather_source(typed)


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_is_said_and_not_asked_again(status: int) -> None:
    asked = []

    class _Refusing:
        def get(self, url):
            asked.append(url)
            return _FakeResp(status, {})

    with pytest.raises(WeatherRefusedError, match=str(status)) as caught:
        asyncio.run(_fetch_parsed(_Refusing(), "http://x/?apikey=secret", parse_weather))
    assert len(asked) == 1 and "secret" not in str(caught.value)


def _said_by(source: WeatherSource, write) -> str:
    """What is left of an error that quotes the request, the address written the way ``write`` writes it."""

    class _Failing:
        def get(self, url):
            raise OSError(f"429, message='Too many redirects', url='{write(url)}'")

    with pytest.raises(OSError) as caught:
        asyncio.run(fetch_weather(_Failing(), 48.1234, 2.5678, source=source))
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    return str(caught.value)


@pytest.mark.parametrize("key", ["k-123", "ab/cd+ef=="])
@pytest.mark.parametrize("address", ["", "https://relay.example/home-7"])
def test_an_error_that_quotes_the_request_gives_neither_the_key_nor_the_home(address: str, key: str) -> None:
    # As we wrote it, and as aiohttp rewrites it: the slash left alone, the rest encoded.
    for write in (str, lambda url: url.replace("%2F", "/"), lambda url: url.split("example")[-1]):
        said = _said_by(weather_source(address, key), write)
        assert "429" in said and "Too many redirects" in said
        assert not any(secret in said for secret in (key, "ab/cd", "home-7", "relay", "48.12", "2.56", "apikey"))


def test_the_public_service_does_not_tell_where_the_home_is_either() -> None:
    said = _said_by(WeatherSource(), str)
    assert "429" in said and "48.12" not in said and "2.56" not in said


def test_an_error_without_an_address_is_left_as_it_is() -> None:
    err = OSError("Cannot connect to host api.open-meteo.com:443")
    assert _without_address(err, WeatherSource()) is err
    relay = weather_source("https://relay.example")
    assert "relay" not in str(_without_address(OSError("Cannot connect to host relay.example:443"), relay))


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("all openmeteo tests passed")
