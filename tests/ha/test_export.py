"""The forecast over HTTP, for evcc."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from homeassistant.setup import async_setup_component

from custom_components.helios_forecast import export
from custom_components.helios_forecast.const import DOMAIN
from custom_components.helios_forecast.forecast import ForecastPoint

_PARIS = timezone(timedelta(hours=2))


def _points(start: datetime, n: int = 8) -> list[ForecastPoint]:
    return [ForecastPoint(t=start + timedelta(minutes=15 * i), pv_w=100.4 * i, pv_raw_w=0.0) for i in range(n)]


def test_slots_start_with_the_one_in_progress_and_are_in_utc() -> None:
    start = datetime(2026, 6, 20, 12, tzinfo=_PARIS)
    slots = export.evcc_slots(_points(start), start + timedelta(minutes=20))
    assert slots[0] == {"start": "2026-06-20T10:15:00Z", "end": "2026-06-20T10:30:00Z", "value": 100}
    assert slots[-1]["end"] == "2026-06-20T12:00:00Z" and len(slots) == 7
    assert export.evcc_slots([], start) == []


async def test_the_address_is_behind_authentication_and_names_the_installations(
    hass, hass_client, hass_client_no_auth
) -> None:
    assert await async_setup_component(hass, "http", {})
    now = datetime.now(timezone.utc)
    one, two = (
        SimpleNamespace(data=SimpleNamespace(points=_points(now)), entry=SimpleNamespace(title=t)) for t in ("A", "B")
    )
    hass.data[DOMAIN] = {"one": one}
    export.async_register(hass)
    export.async_register(hass)  # a second entry registers nothing twice
    url = export.EvccView.url
    assert (await (await hass_client_no_auth()).get(url)).status == 401

    client = await hass_client()
    answer = await client.get(url)
    assert answer.status == 200 and len(await answer.json()) == 8
    hass.data[DOMAIN]["two"] = two
    answer = await client.get(url)
    assert answer.status == 400 and (await answer.json())["entries"] == {"one": "A", "two": "B"}
    assert (await client.get(url, params={"entry_id": "two"})).status == 200
    assert (await client.get(url, params={"entry_id": "nobody"})).status == 404
