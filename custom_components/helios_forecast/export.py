"""The forecast over HTTP, in the shape evcc reads (#43).

``GET /api/helios_forecast/evcc`` answers a JSON array of ``{"start", "end", "value"}``, watts per quarter of an hour from
now on, in UTC: evcc's custom solar forecast. Behind Home Assistant's own authentication, with a long-lived
access token. ``?entry_id=`` picks an installation when there are several.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any, List

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .forecast import ForecastPoint

_REGISTERED = f"{DOMAIN}_export_registered"


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the view once for the whole integration."""
    if hass.data.get(_REGISTERED) or hass.http is None:
        return
    hass.data[_REGISTERED] = True
    hass.http.register_view(EvccView())


def evcc_slots(points: List[ForecastPoint], now: datetime) -> List[dict[str, Any]]:
    """The points from the one in progress on, each lasting until the next."""
    if len(points) < 2:
        return []
    ends = [p.t for p in points[1:]] + [points[-1].t + (points[-1].t - points[-2].t)]
    return [
        {"start": _rfc3339(p.t), "end": _rfc3339(end), "value": round(p.pv_w)}
        for p, end in zip(points, ends)
        if end > now and end - p.t <= timedelta(hours=1)
    ]


def _rfc3339(moment: datetime) -> str:
    return dt_util.as_utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


class EvccView(HomeAssistantView):
    """See the module docstring."""

    url = "/api/helios_forecast/evcc"
    name = "api:helios_forecast:evcc"

    async def get(self, request: web.Request) -> web.Response:
        coordinators = dict(request.app["hass"].data.get(DOMAIN, {}))
        entry_id = request.query.get("entry_id")
        if entry_id is None and len(coordinators) == 1:
            entry_id = next(iter(coordinators))
        if entry_id is None:
            names = {key: c.entry.title for key, c in coordinators.items()}
            return self.json({"message": "say which installation with ?entry_id=", "entries": names}, 400)
        coordinator = coordinators.get(entry_id)
        if coordinator is None or coordinator.data is None:
            return self.json_message("no forecast for that entry", HTTPStatus.NOT_FOUND)
        return self.json(evcc_slots(coordinator.data.points, dt_util.utcnow()))
