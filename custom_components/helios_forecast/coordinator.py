"""DataUpdateCoordinator: fetch Open-Meteo + recorder history and build the forecast.

Runs the model on a timer, holding the assembled points and the derived summary.
One combined Open-Meteo fetch per refresh (60 past days for the learning, 7 future
days for the forecast), regardless of how many panel orientations are configured;
the model splits that single weather series across orientations itself. The learned
residual map is built from the recorder's own production / SoC history.
"""

from __future__ import annotations

import asyncio
import math
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any, Dict, List, NamedTuple, Optional, Set

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.models import StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .config import (
    BATTERY_ENTITIES,
    battery_expected,
    battery_from_config,
    grid_limits_from_config,
    benchmark_enabled_from_config,
    inverter_max_w_from_config,
    layout_from_config,
    learning_from_config,
    lines_from_config,
    location_from_config,
    trend_anchor_hour_from_config,
    CONF_WEATHER_API_KEY,
    CONF_WEATHER_URL,
    curtailment_entity_from_config,
    BatteryConfig,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_CHARGE_SCHEDULE,
    CONF_BATTERY_DISCHARGE_SCHEDULE,
    CONF_BATTERY_SOC_ENTITY,
    CONF_INVERTER_MAX_KW,
    GridLimits,
)
from .checkup import (
    EntitySnapshot,
    Problem,
    check_config,
    check_benchmark_quality,
    check_consumption_coverage,
    check_entities,
    check_production_history,
)
from . import gain, repairs
from .archive import metadata as archive_metadata
from .analog import build_library, enrich_archive_points, enrich_points
from .curtailment import FULL_SOC_PCT, flag_curtailed, on_intervals_from_states
from .battery import BatterySocPoint, Step, Window, walk
from .benchmark import DEFAULT_ENDPOINT, async_upload, build_payload
from .consumption import ConsumptionProfile, ConsumptionSources, build_consumption_profile, consumption_sources
from .trend import TodayTrend, TrendReference, compute_trend, should_capture
from .const import DOMAIN
from .forecast import ForecastPoint, build_forecast_series, hardware_power_limit_w
from .limits import hold_to_measured, hold_to_room, window_from_schedule
from .openmeteo import (
    LIGHT_MODELS,
    WeatherSeries,
    fetch_weather,
    is_continuous,
    merge_weather,
    pick_models_for_location,
    series_from_dict,
    series_to_dict,
    weather_source,
)
from .refresh import REUSE_MAX_AGE, WEATHER_MAX_AGE, past_days_needed
from .reliability import SKILL_WINDOW_DAYS, Reliability, compute_reliability
from .statistics import (
    ARCHIVED_SERIES,
    FORECAST_ENERGY_KEY,
    FORECAST_POWER_KEY,
    WEATHER_FIELDS,
    external_statistic_id,
    forecast_statistics,
    hourly_statistics,
    observed_snapshot,
    weather_forecast_series,
)
from .solar.snow import snowy_hours
from .solar.residual import (
    LEARN_DAYS,
    ProductionBucket,
    SkyResidualInput,
    build_sky_residual_map,
    without_catch_ups,
)
from .summary import ForecastSummary, summarize

# The interface has no entity to borrow a name from for these series, so the metadata carries one.
# The unit and the name every archived series is written with, taken from the one list the
# migration also reads, so a series cannot be written under one unit and moved under another.
_SERIES: Dict[str, tuple[str, str]] = {key: (unit, name) for key, unit, name in ARCHIVED_SERIES}

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(minutes=30)
# How far back the weather archive keeps re-offering its hours. Open-Meteo publishes a past hour with
# a delay, so the most recently completed hours routinely carry no value yet, and an archive that
# moved its high-water mark past them would skip them for good: a refresh with an older hour to write
# leapfrogs the one that has not arrived. Re-offering costs nothing, the write is an upsert, and an
# hour that never arrives is given up at the end of this window rather than rescanning for ever.
ARCHIVE_RETRY_HOURS = 6
# The stored weather is rewritten this often at the most: it only has to spare a restart the history, and
# a database directory often sits on an SD card.
WEATHER_SAVE_INTERVAL = timedelta(hours=6)
WEATHER_SAVE_DELAY_S = 60
STEP_MINUTES = 15
FORECAST_DAYS = 7
# How far ahead the battery SoC projection runs. Reaches past the FOLLOWING day's solar peak, so a
# chart reading the projection past that point sees it recover rather than reading as stuck at the
# reserve floor. The PV forecast itself already reaches FORECAST_DAYS ahead, so this only uses
# points already being fetched, nothing new to source.
BATTERY_SOC_HORIZON_HOURS = 48.0
# How long the forecast of a past hour is kept as it was issued, for whoever looks back at a day (#74).
ISSUED_DAYS = 90
ISSUED_SAVE_INTERVAL = timedelta(hours=1)


class _BatteryPlan(NamedTuple):
    """What the walk starts from: the battery (None without one), its level, and the programmed windows."""

    battery: Optional[BatteryConfig]
    start: float
    profile: ConsumptionProfile
    charging: Optional[Window]
    discharging: Optional[Window]


@dataclass
class ForecastData:
    """One refresh worth of output."""

    points: List[ForecastPoint]
    summary: ForecastSummary
    # Current-hour observed weather, keyed by WEATHER_FIELDS key, feeds the
    # weather sensor entities.
    observed: Dict[str, Optional[float]]
    # Forward-looking hourly series per weather field (today + horizon), keyed by
    # WEATHER_FIELDS key, exposed as each weather sensor's `forecast` attribute for
    # charting.
    weather_forecast: Dict[str, List[dict]]
    # Forecast reliability index (0..100) and its components, feeds the
    # reliability sensor.
    reliability: Reliability
    # Today's outlook versus its frozen daily reference (default 06:00), feeds
    # the today-trend sensor.
    trend: TodayTrend
    # Projected battery state of charge over the next BATTERY_SOC_HORIZON_HOURS (15-min points), from the PV forecast
    # against the learned consumption profile. Empty when the battery feature is off or has no
    # usable input (no capacity / SoC entity / consumption history). Feeds the SoC sensor + service.
    battery_soc: List[BatterySocPoint]
    # The curve the summary adds up: ``points``, its elapsed steps as the learning corrects them.
    served: List[ForecastPoint]


class HeliosForecastCoordinator(DataUpdateCoordinator[ForecastData]):
    """Fetches Open-Meteo + recorder history and assembles the PV forecast."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=UPDATE_INTERVAL)
        self.entry = entry
        # Last weather window fetched, kept so the statistics archive can be written both at the
        # end of a refresh and once at setup (so the first backfill lands immediately).
        self.weather_series: Optional[WeatherSeries] = None
        # Predicted-production statistic rows from the most recent refresh, keyed by series key.
        # Written to HA statistics by write_forecast_statistics, both at the end of a refresh and
        # once at setup (first backfill).
        self._forecast_stat_rows: Dict[str, List[Dict[str, Any]]] = {}
        # Hourly predicted points over the past window (now - LEARN_DAYS .. current hour), kept so
        # the detail websocket can serve the past forecast curve the live `points` (today onward) do
        # not cover.
        self.archive_points: List[ForecastPoint] = []
        # Today's already-elapsed live points with the archive's analog clamp applied, for the card's series:
        # the stretch between the archive's last hour and now, which the live series deliberately leaves raw.
        self.elapsed_points: List[ForecastPoint] = []
        # The UTC hour the archive was last recomputed. The 60-day past curve only changes at its
        # trailing hour, so it is rebuilt once an hour rather than on every 30-minute refresh.
        self._last_archive_hour: Optional[datetime] = None
        # How far the weather archive is considered settled: the newest hour written, less the window
        # it keeps re-offering, so it deliberately lags what has been written. A refresh imports only
        # the hours after it; the full 60-day backfill (self-heal) runs once at startup.
        self._last_weather_stat_hour: Optional[datetime] = None
        # When the weather series in hand was actually fetched. A refresh that reuses an older series
        # knows the past only up to here, so the archive stops there instead of at the wall clock.
        self._weather_fetched_at: Optional[datetime] = None
        # The weather in hand, kept on disk so that a restart does not ask for sixty days again.
        self._weather_store: Store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.weather")
        self._weather_loaded = False
        # The place and models the series in hand is for: changing the home does not restart this.
        self._weather_place: Optional[str] = None
        self._weather_saved_at: Optional[datetime] = None
        # Home consumption profile for the SoC projection; rebuilt hourly by _consumption_profile_for.
        self._consumption_profile: Optional[ConsumptionProfile] = None
        self._last_consumption_hour: Optional[datetime] = None
        # Production history (recorder change buckets) from the most recent refresh, kept so the
        # reliability index can reuse it without a second recorder fetch.
        self._production_buckets: List[ProductionBucket] = []
        # The same history before anything is left out of it, which is what the check-up judges.
        self._production_as_read: List[ProductionBucket] = []
        # Persisted today-trend reference (frozen daily snapshot of the predicted total). Survives
        # restarts so the morning anchor is not lost when HA restarts mid-day.
        self._trend_store: Store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.trend")
        self._trend_ref: Optional[TrendReference] = None
        self._trend_loaded = False
        # What was predicted for each recent day, written down before that day happened. The only way
        # the skill term measures anything: the archive is rebuilt every hour by a model fitted on the
        # very production it would be compared against.
        self._skill_store: Store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.day_ahead")
        self._day_ahead: Dict[date, float] = {}
        self._day_ahead_loaded = False
        # Tomorrow's total by the physics alone and by the learning, written down together (gain.py).
        self._gain_store: Store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.gain")
        self._gain_pairs: Dict[date, gain.Pair] = {}
        self._gain_loaded = False
        # What was forecast for each hour, as it stood when that hour began: hour (epoch seconds) -> Wh. The archive
        # is rebuilt with today's knowledge, so it cannot say how the forecast of last Tuesday turned out.
        self._issued_store: Store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.issued")
        self._issued: Dict[int, float] = {}
        self._issued_loaded = False
        self._issued_saved_at: Optional[datetime] = None
        # The last value each battery entity gave, so that one gone quiet does not change the battery's size.
        self._battery_values: Dict[str, float] = {}
        # The limits are configured but the battery has not answered yet: this refresh forecasts what the sun offers,
        # and nothing that is written down once and for good may be taken from it.
        self._limits_waiting = False
        # Last-logged reason the battery SoC projection was skipped, so _battery_off() warns once per reason.
        self._battery_off_logged: Optional[str] = None
        # Benchmark: the hour whose prediction was last handed to the collector, this integration's
        # own version string (read once from the manifest, and what the collector gates on), and the
        # collector's latest verdict on this installation, which the check-up turns into a repair.
        self._last_upload_hour: Optional[datetime] = None
        self._version: Optional[str] = None
        self._benchmark_quality: Optional[Dict[str, Any]] = None
        # The check-up (checkup.py): the problems found by the latest pass, the repair issues published
        # for them, and whether the production history could be read this refresh (a fetch that failed is
        # not a silent meter).
        self.problems: List[Problem] = []
        self._issue_ids: Set[str] = set()
        self._production_history_read = False

    @property
    def _history_ready(self) -> bool:
        """Whether the recorder may be read. While Home Assistant starts it is still catching up, for minutes
        on a large database, and a setup that waits on it is cancelled with every sensor unavailable
        until someone reloads the entry (#102). The first refresh then makes do with physics and weather,
        and the one asked for at the started event (async_setup_entry) learns."""
        return self.hass.state is CoreState.running

    def _config(self) -> Dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    @property
    def consumption_coverage(self) -> Dict[str, float]:
        """Per-source coverage of the consumption profile in use, empty when there is none."""
        return dict(self._consumption_profile.coverage) if self._consumption_profile is not None else {}

    # --- check-up -------------------------------------------------------------------------------

    def _snapshot(self, entity_id: Optional[str]) -> Optional[EntitySnapshot]:
        """What the check-up needs to know of an entity right now."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return EntitySnapshot(entity_id, exists=False)
        attrs = state.attributes
        return EntitySnapshot(
            entity_id,
            exists=True,
            state=state.state,
            unit=attrs.get("unit_of_measurement"),
            device_class=attrs.get("device_class"),
            state_class=attrs.get("state_class"),
        )

    def _check_configuration(self, data: Dict[str, Any]) -> List[Problem]:
        """The configuration and the entities it names. Entities are only judged once Home Assistant is
        running: during startup they routinely do not exist yet, and a false alarm that clears itself
        half an hour later is worse than none."""
        problems = check_config(data, self.hass.config.latitude, self.hass.config.longitude)
        if self.hass.state is CoreState.running:
            problems += check_entities(
                data,
                self._snapshot(learning_from_config(data)),
                self._snapshot(data.get(CONF_BATTERY_SOC_ENTITY) or None),
                self._snapshot(curtailment_entity_from_config(data)),
            )
        return problems

    @callback
    def _publish_problems(self, problems: List[Problem], *, retire: bool = True) -> None:
        self.problems = list(problems)
        self._issue_ids = repairs.sync(self.hass, self.entry, self.problems, self._issue_ids, retire=retire)

    @callback
    def clear_problems(self) -> None:
        repairs.clear(self.hass, self.entry)
        self._issue_ids = set()
        self.problems = []

    async def _async_update_data(self) -> ForecastData:
        data = self._config()
        lat, lon = location_from_config(data, self.hass.config.latitude, self.hass.config.longitude)
        layout = layout_from_config(data)
        cap = inverter_max_w_from_config(data)
        session = async_get_clientsession(self.hass)

        # The configuration is judged before anything is fetched, so a wrong field shows up even when the
        # weather service is down; the data checks join the list as the refresh reads each source.
        problems = self._check_configuration(data)
        # Adds only: the data checks have not run yet, and retiring on a partial list would delete
        # every issue they raised and create it again at the end of this same refresh.
        self._publish_problems(problems, retire=False)

        failure = "Open-Meteo returned no weather data"
        cause: Optional[Exception] = None
        try:
            weather = await self._weather(session, lat, lon)
        except Exception as err:  # noqa: BLE001 - no network and no answer are the same to a forecast
            weather, failure, cause = None, f"Open-Meteo fetch failed: {err}", err
        # A fetch that failed should not blank the forecast: reuse the last good one so the model still
        # runs, for up to a day. What that series does not gain is knowledge of
        # the hours since, which is why the archive is bounded by the fetch instant; with nothing in
        # hand, or nothing recent enough, the refresh still fails.
        if weather is None and self.weather_series is not None and self._may_reuse_weather():
            _LOGGER.warning("%s; reusing the last successful fetch", failure)
            weather = self.weather_series
        if weather is None:
            raise UpdateFailed(failure) from cause

        now = dt_util.now()  # local-aware, drives the local-day boundaries
        residual_map = await self._build_residual_map(data, lat, lon, layout, cap, weather, now)
        production_entity = learning_from_config(data)
        if production_entity and self._production_history_read:
            problems += check_production_history(
                self._production_as_read, production_entity, lat, lon, layout.total_kwp, now, LEARN_DAYS
            )

        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=FORECAST_DAYS)
        # The pipeline is CPU-bound pure Python (sub-hourly walk, analog scan, 60-day archive); each heavy
        # stage runs in the executor so a refresh never blocks the event loop.
        points = await self.hass.async_add_executor_job(
            partial(
                build_forecast_series,
                weather,
                layout,
                lat,
                lon,
                inverter_max_w=cap,
                start=start,
                end=end,
                step_minutes=STEP_MINUTES,
                residual_map=residual_map,
            )
        )
        # Analog-ensemble refinement: blend the median of past actual production under similar
        # conditions into the future points and attach the P10/P90 uncertainty band. Reuses the same
        # production history fetched for the residual map.
        analog_library = await self.hass.async_add_executor_job(
            build_library, self._production_buckets, weather, lat, lon, layout, cap
        )
        final_cap = hardware_power_limit_w(layout, cap)
        data = self._with_battery_entities(data)
        limits = grid_limits_from_config(data)
        points = await self.hass.async_add_executor_job(
            enrich_points, points, analog_library, weather, lat, lon, now, final_cap
        )
        # The live series keeps its elapsed points raw on purpose (what the forecast said at the time), but the
        # card draws them next to the archive's clamped hours, where a raw point hugs the nameplate ceiling for
        # up to an hour before the archive catches up. Serve the card a clamped copy of that stretch instead.
        self.elapsed_points = await self.hass.async_add_executor_job(
            enrich_archive_points, [p for p in points if p.t < now], analog_library, weather, lat, lon, final_cap
        )

        # What the sun offers, before the installation's own limits: the benchmark scores the sky.
        potential = points
        battery_soc, steps = await self._battery_steps(data, points, now, limits)
        if limits is not None:
            points = hold_to_room(hold_to_measured(points, self._production_buckets), steps, now)
            self.elapsed_points = hold_to_room(
                hold_to_measured(self.elapsed_points, self._production_buckets), steps, now
            )

        # The sensors read the same curve the card draws: clamped up to now, raw after it. "Now" always
        # falls inside a step that began in the past, so power_now used to answer from a raw elapsed
        # point while the card showed the clamped one for that very instant, and on a shaded roof the
        # two disagreed by the whole height of the learned ceiling.
        served = self.elapsed_points + [p for p in points if p.t >= now]
        summary = await self.hass.async_add_executor_job(
            partial(summarize, served, now=now, tz=dt_util.DEFAULT_TIME_ZONE, step_minutes=STEP_MINUTES)
        )

        now_utc = dt_util.utcnow()
        self.write_weather_statistics(now_utc)
        observed = observed_snapshot(weather, now_utc)
        # Forward-looking weather per field (from today's local midnight), for the sensors'
        # `forecast` chart attribute. Shares the `start` used by the power forecast.
        weather_forecast = weather_forecast_series(weather, start, dt_util.DEFAULT_TIME_ZONE)

        # Archive the predicted production over the past 60-day window at an hourly step, for HA's
        # long-term statistics and the card's past curve. The past only changes at its trailing hour, so
        # rebuild it at most once an hour rather than on every 30-minute refresh (a big CPU saving).
        # Not before the history is in: the archive would be written over with an uncorrected curve.
        archive_hour = now_utc.replace(minute=0, second=0, microsecond=0)
        if self._last_archive_hour != archive_hour and self._history_ready:
            self.archive_points = await self.hass.async_add_executor_job(
                self._compute_archive_points, now_utc, weather, layout, lat, lon, cap, residual_map, analog_library
            )
            if limits is not None:
                self.archive_points = hold_to_measured(self.archive_points, self._production_buckets)
            self._forecast_stat_rows = await self.hass.async_add_executor_job(forecast_statistics, self.archive_points)
            self.write_forecast_statistics()
            self._last_archive_hour = archive_hour

        # Reliability index: blends learning maturity, day-ahead-versus-measured skill and today's
        # cloud predictability. Reuses the production history already fetched for the residual map, so
        # no extra recorder work.
        day_ahead = await self._record_day_ahead(now, summary)
        await self._record_gain(now, summary, data)
        reliability = await self.hass.async_add_executor_job(
            compute_reliability, self._production_buckets, day_ahead, weather, now, dt_util.DEFAULT_TIME_ZONE
        )

        trend = await self._today_trend(data, now, summary)
        await self._keep_issued(summary, now_utc)
        if self._consumption_profile is not None:
            problems += check_consumption_coverage(self._consumption_profile.coverage)
        # The collector's verdict on this installation is re-stated on every refresh, not only on the
        # upload that brought it: the publish below replaces the whole list, so a verdict added by the
        # upload alone would be wiped by the next refresh half an hour later.
        problems += check_benchmark_quality(self._benchmark_quality)
        # What the history alone can tell has not been looked at yet: its issues stay as they are.
        self._publish_problems(problems, retire=self._history_ready)
        if self._history_ready:
            await self._maybe_upload_benchmark(data, lat, lon, potential, reliability, now_utc)

        return ForecastData(
            points=points,
            summary=summary,
            observed=observed,
            weather_forecast=weather_forecast,
            reliability=reliability,
            trend=trend,
            battery_soc=battery_soc,
            served=served,
        )

    async def _weather(self, session, lat: float, lon: float) -> Optional[WeatherSeries]:
        """The weather for this refresh, asking the service only for what is not already here.

        One combined window: LEARN_DAYS past days feed the learning, the future days the forecast. The past
        does not change, so it is downloaded once, then completed: later fetches carry the forecast and
        the last days only. Nothing at all is asked while the series in hand is recent (refresh.py).
        None when the service gave no usable answer.

        Open-Meteo answers whole UTC days while the horizon runs on local midnights, so west of
        Greenwich the last local day ends after the final UTC hour of a FORECAST_DAYS window; one day of
        slack covers every offset, and build_forecast_series stops at the weather either way.
        """
        place = f"{lat:.4f},{lon:.4f},{','.join((*pick_models_for_location(lat, lon), *LIGHT_MODELS))}"
        await self._load_weather(place)
        if self._weather_place != place:
            # The home moved, or its models did. What is held belongs elsewhere, history included.
            self.weather_series = self._weather_fetched_at = self._weather_saved_at = None
            self._weather_place = place
        now = dt_util.utcnow()
        held = self.weather_series
        if held is not None and self._weather_fetched_at is not None:
            if timedelta(0) <= now - self._weather_fetched_at < WEATHER_MAX_AGE:
                return held
            # Whichever stops first: the hours known when it was fetched, or the hours the answer carried.
            past_days = past_days_needed(min(self._weather_fetched_at, held.times[-1]), now, LEARN_DAYS)
        else:
            past_days = LEARN_DAYS

        config = self._config()
        source = weather_source(config.get(CONF_WEATHER_URL), config.get(CONF_WEATHER_API_KEY))
        fresh = await fetch_weather(
            session, lat, lon, past_days=past_days, forecast_days=FORECAST_DAYS + 1, source=source
        )
        if fresh is None:
            return None
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=LEARN_DAYS)
        series = merge_weather(held, fresh, start)
        if past_days < LEARN_DAYS and not is_continuous(series):
            # A hole in the middle would be read as hours without sun. Start over from the full window.
            whole = await fetch_weather(
                session, lat, lon, past_days=LEARN_DAYS, forecast_days=FORECAST_DAYS + 1, source=source
            )
            if whole is None:
                return None
            series = whole
        # Together, and here: were the instant kept now and the series only once the refresh is through, a
        # later step that fails would leave the old series dated as new. It would then be served without
        # asking, and the hours it had only forecast would never be asked for again.
        self.weather_series = series
        self._weather_fetched_at = now
        self._save_weather(place, series, now)
        return series

    def _may_reuse_weather(self) -> bool:
        """Whether the series in hand may stand in for an answer that did not come. For a day, and no longer:
        past that, sensors that say they do not know are worth more than figures nobody can tell are old."""
        fetched_at = self._weather_fetched_at
        return fetched_at is not None and dt_util.utcnow() - fetched_at < REUSE_MAX_AGE

    async def _load_weather(self, place: str) -> None:
        """Take up the weather the previous session left, when it is for this place and these models."""
        if self._weather_loaded:
            return
        self._weather_loaded = True
        stored = await self._weather_store.async_load()
        if not isinstance(stored, dict) or stored.get("place") != place:
            return
        fetched_at = dt_util.parse_datetime(str(stored.get("fetched_at")))
        series = series_from_dict(stored.get("series") or {})
        if series is None or fetched_at is None or fetched_at.tzinfo is None or fetched_at > dt_util.utcnow():
            return
        self.weather_series = series
        self._weather_place = place
        self._weather_fetched_at = self._weather_saved_at = fetched_at

    @callback
    def _save_weather(self, place: str, series: WeatherSeries, now: datetime) -> None:
        if self._weather_saved_at is not None and now - self._weather_saved_at < WEATHER_SAVE_INTERVAL:
            return
        if not is_continuous(series):
            return
        self._weather_saved_at = now
        self._weather_store.async_delay_save(
            lambda: {"place": place, "fetched_at": now.isoformat(), "series": series_to_dict(series)},
            WEATHER_SAVE_DELAY_S,
        )

    def _with_battery_entities(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """The configuration with each battery value its entity gives in place of the number typed (#70).

        An entity that says nothing for now leaves its last value in force, and the number typed before it has
        ever spoken: a battery does not change size because its integration is restarting.
        """
        out = dict(data)
        for entity_key, number_key in BATTERY_ENTITIES:
            entity_id = data.get(entity_key)
            if not entity_id:
                continue
            state = self.hass.states.get(entity_id)
            try:
                value = float(state.state) if state is not None else math.nan
            except ValueError:
                value = math.nan
            if math.isfinite(value) and value >= 0:
                if state is not None and state.attributes.get("unit_of_measurement") == "Wh":
                    value /= 1000.0
                self._battery_values[entity_id] = value
            if entity_id in self._battery_values:
                out[number_key] = self._battery_values[entity_id]
        return out

    async def _battery_steps(
        self, data: Dict[str, Any], points: List[ForecastPoint], now: datetime, limits: Optional[GridLimits]
    ) -> tuple[List[BatterySocPoint], List[Step]]:
        """The battery's projected level over BATTERY_SOC_HORIZON_HOURS, and every step of the walk it comes from.

        Both empty when the walk has nothing to start from. The steps cover the whole forecast when the
        installation has limits to apply; the published level keeps its two days, past which it says little.
        """
        plan = await self._battery_plan(data, now, limits)
        if plan is None:
            return [], []
        steps = await self.hass.async_add_executor_job(
            partial(
                walk,
                plan.battery,
                plan.start,
                points,
                plan.profile,
                now=now,
                tz=dt_util.DEFAULT_TIME_ZONE,
                horizon_hours=BATTERY_SOC_HORIZON_HOURS if limits is None else 24.0 * (FORECAST_DAYS + 1),
                step_minutes=STEP_MINUTES,
                limits=limits or GridLimits(),
                charging=plan.charging,
                discharging=plan.discharging,
            )
        )
        end = now + timedelta(hours=BATTERY_SOC_HORIZON_HOURS)
        level = [BatterySocPoint(t=s.t, soc=s.soc) for s in steps if s.t < end] if plan.battery is not None else []
        return level, steps

    async def _battery_plan(
        self, data: Dict[str, Any], now: datetime, limits: Optional[GridLimits]
    ) -> Optional[_BatteryPlan]:
        """What the walk needs, or None, the reason logged, when a piece of it is missing.

        The battery config (capacity + live SoC entity), a current SoC reading to start from, and a
        consumption profile derived from the Energy dashboard. An installation without a battery but with
        limits only needs the last. Any missing piece leaves the walk off rather than guessing.
        """
        battery = battery_from_config(data)
        start = 0.0
        self._limits_waiting = False
        if battery is None and battery_expected(data):
            # Its size comes from an entity that has not spoken yet. Walked without it, the installation would be
            # held to what a house with no battery can use.
            self._limits_waiting = limits is not None
            self._battery_off("the entity the battery capacity is read from has no value yet", transient=True)
            return None
        if battery is None and limits is None:
            self._battery_off(
                "no battery is configured in the integration options (set the battery capacity and the "
                "live SoC entity to enable it)",
                not_applicable=True,
            )
            return None
        if battery is None:
            # Limits alone, and the walk would send the sun nowhere but to the house while a battery fills.
            sources = await self._energy_sources()
            if sources is not None and sources.battery:
                self._battery_off(
                    "the limits of the installation are not applied: the Energy dashboard has a battery that Helios "
                    "Forecast knows nothing of (set its capacity and its state of charge sensor in the options)"
                )
                return None
        if battery is not None:
            soc_state = self.hass.states.get(battery.soc_entity)
            if soc_state is None or soc_state.state in ("unknown", "unavailable"):
                # Transient at startup or while the battery integration warms up. A state listener re-projects
                # the moment the entity comes back (see async_setup_entry), so this is logged gently rather
                # than as a misconfiguration.
                self._limits_waiting = limits is not None
                self._battery_off(f"the SoC entity {battery.soc_entity} is unavailable", transient=True)
                return None
            try:
                start = float(soc_state.state) / 100.0
            except (TypeError, ValueError):
                self._battery_off(
                    f"the SoC entity {battery.soc_entity} reads '{soc_state.state}', which is not a 0-100 number"
                )
                return None

        ready = self._history_ready
        profile = await self._consumption_profile_for(now)
        if profile is None and not ready:
            # Not read before Home Assistant runs: expected at every start, and in words of its own, or the
            # warning below would count as already said if the consumption were still missing afterwards (#110).
            self._battery_off("home consumption is read once Home Assistant has started", transient=True)
            return None
        if profile is None:
            self._battery_off(
                "home consumption is not available yet from the Energy dashboard, so there is nothing to "
                "discharge against"
            )
            return None
        self._battery_off_logged = None
        return _BatteryPlan(
            battery,
            start,
            profile,
            await self._schedule_window(data.get(CONF_BATTERY_CHARGE_SCHEDULE)),
            await self._schedule_window(data.get(CONF_BATTERY_DISCHARGE_SCHEDULE)),
        )

    async def _schedule_window(self, entity_id: Optional[str]) -> Optional[Window]:
        """The week a schedule helper describes, as a test on an instant. Best-effort: a helper that was
        deleted or does not answer leaves the battery following the house."""
        if not entity_id:
            return None
        try:
            answer = await self.hass.services.async_call(
                "schedule", "get_schedule", {"entity_id": entity_id}, blocking=True, return_response=True
            )
            week = (answer or {}).get(entity_id)
            return window_from_schedule(week) if isinstance(week, dict) else None
        except Exception as err:  # noqa: BLE001 - see the docstring
            _LOGGER.debug("Schedule %s could not be read: %s", entity_id, err)
            return None

    def _battery_off(self, reason: str, *, transient: bool = False, not_applicable: bool = False) -> None:
        """No battery walk this time, logging the reason once per distinct reason (re-armed on recovery) so a
        steady 'off' does not spam the log. ``transient`` (Home Assistant still starting, or an entity briefly
        unavailable; retried by itself) and ``not_applicable`` (no battery configured) log at INFO; anything
        else is an actionable misconfiguration and logs at WARNING."""
        if self._battery_off_logged != reason:
            if transient:
                _LOGGER.info("Helios battery SoC projection is off (transient, will retry): %s", reason)
            elif not_applicable:
                _LOGGER.info("Helios battery SoC projection is off: %s", reason)
            else:
                _LOGGER.warning("Helios battery SoC projection is off: %s", reason)
            self._battery_off_logged = reason

    async def _energy_sources(self) -> Optional[ConsumptionSources]:
        """The meters the Energy dashboard is set up with, None when it cannot be read."""
        try:
            from homeassistant.components.energy import async_get_manager

            manager = await async_get_manager(self.hass)
            return consumption_sources(manager.data)
        except Exception as err:  # noqa: BLE001 - the SoC projection is best-effort, the forecast still renders
            _LOGGER.warning("Helios battery projection: Energy dashboard unavailable, SoC skipped: %s", err)
            return None

    async def _consumption_profile_for(self, now) -> Optional[ConsumptionProfile]:
        """Home consumption profile from the Energy dashboard, rebuilt at most once an hour.

        The multi-sensor 60-day recorder fetch is the expensive part, so it runs on the archive's hourly
        cadence rather than on every 30-minute refresh; a 60-day average is stable within the hour, and
        the cached profile is reused in between. The hour marker is set as soon as a build is attempted,
        whether or not it yields a profile, so an unconfigured or history-less Energy dashboard is not
        re-queried every 30 minutes either. A transient Energy-dashboard problem keeps the last-good
        profile instead of dropping the projection. Consumption is signed so the ids sum to it: solar +
        grid import - export + battery discharge - charge.
        """
        this_hour = now.replace(minute=0, second=0, microsecond=0)
        if self._last_consumption_hour == this_hour or not self._history_ready:
            return self._consumption_profile
        self._last_consumption_hour = this_hour

        sources = await self._energy_sources()
        if sources is None:
            return self._consumption_profile
        if not sources.signed:
            _LOGGER.warning(
                "Helios battery projection: the Energy dashboard has no configured sources, so home "
                "consumption cannot be derived and the SoC projection stays off"
            )
            return self._consumption_profile

        learn_start = now - timedelta(days=LEARN_DAYS)
        ids = list(sources.signed)
        fetched = await asyncio.gather(
            *(self._fetch_change_buckets(stat_id, learn_start, now) for stat_id in ids),
            return_exceptions=True,
        )
        buckets_by_id: Dict[str, List[ProductionBucket]] = {}
        for stat_id, result in zip(ids, fetched):
            if isinstance(result, BaseException):
                _LOGGER.warning(
                    "Helios battery projection: recorder fetch failed for %s, that source is skipped: %s",
                    stat_id,
                    result,
                )
                continue
            buckets_by_id[stat_id] = result

        profile = build_consumption_profile(sources, buckets_by_id, dt_util.DEFAULT_TIME_ZONE)
        if profile is not None:
            self._consumption_profile = profile
        return self._consumption_profile

    async def _maybe_upload_benchmark(self, data, lat, lon, points, reliability, now_utc) -> None:
        """Hand this hour's prediction to the benchmark collector, when the entry opted in.

        Started beside the refresh instead of inside it: a collector that is slow, unreachable or
        gone must never hold up a forecast. Once an hour, whatever the refresh rate. The whole thing
        is wrapped: an optional upload has no business failing a forecast, so anything that goes
        wrong on the way out is a debug line and nothing more (see benchmark.py).
        """
        if not benchmark_enabled_from_config(data):
            return
        hour = now_utc.replace(minute=0, second=0, microsecond=0)
        if self._last_upload_hour == hour:
            return
        self._last_upload_hour = hour
        try:
            await self._upload_benchmark(data, lat, lon, points, reliability, now_utc)
        except Exception as err:  # noqa: BLE001 - see the docstring
            _LOGGER.debug("Benchmark emission skipped: %s", err)

    async def _upload_benchmark(self, data, lat, lon, points, reliability, now_utc) -> None:
        """Assemble this hour's emission and hand it to a background task."""
        if self._version is None:
            integration = await async_get_integration(self.hass, DOMAIN)
            self._version = str(integration.version)
        payload = build_payload(
            entry_id=self.entry.entry_id,
            version=self._version,
            emitted_at=now_utc,
            latitude=lat,
            longitude=lon,
            lines=lines_from_config(data),
            country=self.hass.config.country,
            inverter_max_kw=data.get(CONF_INVERTER_MAX_KW),
            points=points,
            reliability=reliability,
            production=self._production_buckets,
            has_battery=bool(data.get(CONF_BATTERY_CAPACITY_KWH) and data.get(CONF_BATTERY_SOC_ENTITY)),
            has_curtailment_signal=bool(curtailment_entity_from_config(data)),
        )
        session = async_get_clientsession(self.hass)
        self.entry.async_create_background_task(
            self.hass, self._upload_and_note(session, DEFAULT_ENDPOINT, payload), name=f"{DOMAIN}-benchmark-upload"
        )

    async def _upload_and_note(self, session, url, payload) -> None:
        """Send the emission and keep what the collector said of this installation: an exclusion from
        the public figures is a configuration problem the owner should hear about from here, not from
        the site."""
        answer = await async_upload(session, url, payload)
        if not isinstance(answer, dict) or "quality" not in answer:
            return
        quality = answer.get("quality") if isinstance(answer.get("quality"), dict) else {}
        if quality == self._benchmark_quality:
            return
        self._benchmark_quality = quality
        kept = [p for p in self.problems if p.key != "benchmark_excluded"]
        self._publish_problems(kept + check_benchmark_quality(quality))

    async def _record_day_ahead(self, now: datetime, summary) -> Dict[date, float]:
        """Write down tomorrow's predicted total, once, and return the recent days already written.

        Recorded the first time a day is seen as tomorrow, so the entry is always made before that day
        starts and can never have been fitted on it. The lead time therefore varies with when Home
        Assistant happens to be running, which is fine: what matters is that the prediction is older
        than the measurement it is scored against.
        """
        if not self._day_ahead_loaded:
            stored = await self._skill_store.async_load()
            for key, value in (stored or {}).get("days", {}).items():
                try:
                    self._day_ahead[date.fromisoformat(key)] = float(value)
                except (TypeError, ValueError):
                    continue
            self._day_ahead_loaded = True

        tomorrow = now.date() + timedelta(days=1)
        # Written once and for good, so never from the uncorrected forecast of a starting Home Assistant.
        if self._limits_waiting:
            return self._day_ahead
        if tomorrow not in self._day_ahead and len(summary.days) > 1 and self._history_ready:
            self._day_ahead[tomorrow] = summary.days[1].energy_kwh
            oldest = now.date() - timedelta(days=SKILL_WINDOW_DAYS + 1)
            self._day_ahead = {d: kwh for d, kwh in self._day_ahead.items() if d >= oldest}
            await self._skill_store.async_save(
                {"days": {d.isoformat(): kwh for d, kwh in sorted(self._day_ahead.items())}}
            )
        return self._day_ahead

    @staticmethod
    def _installation(data: Dict[str, Any]) -> str:
        """What makes two days comparable: the panels, the inverter and the meter."""
        return repr((lines_from_config(data), data.get(CONF_INVERTER_MAX_KW), learning_from_config(data)))

    async def _record_gain(self, now: datetime, summary: ForecastSummary, data: Dict[str, Any]) -> None:
        """Write tomorrow down twice, by the physics and by the learning, the first time it is foreseen by both."""
        if not self._gain_loaded:
            self._gain_pairs = gain.load(await self._gain_store.async_load())
            self._gain_loaded = True
        if len(summary.days) < 2 or not self._history_ready or not self._production_buckets:
            return
        day = summary.days[1]
        # What the limits take away is given back: the physics it is compared with knows none.
        learned = day.energy_kwh + day.lost_kwh
        tomorrow = now.date() + timedelta(days=1)
        if gain.record(self._gain_pairs, tomorrow, day.energy_raw_kwh, learned, now, self._installation(data)):
            await self._gain_store.async_save(gain.dump(self._gain_pairs))

    def learning_performance(self) -> Dict[str, Any]:
        """How much closer the learning brought the forecast on this installation, for the diagnostics (#109)."""
        data = self._config()
        lat, lon = location_from_config(data, self.hass.config.latitude, self.hass.config.longitude)
        tz = dt_util.DEFAULT_TIME_ZONE
        actual = gain.complete_days(self._production_buckets, tz, lat, lon)
        return gain.compare(self._gain_pairs, actual, dt_util.now().date(), self._installation(data))

    async def _keep_issued(self, summary: ForecastSummary, now: datetime) -> None:
        """Note what is forecast for each hour still to come, over and over until it begins, then no more.

        Two days ahead, so a day Home Assistant spent switched off keeps the forecast it had been given. Never from
        the uncorrected forecast of a starting Home Assistant.
        """
        if not self._issued_loaded:
            stored = await self._issued_store.async_load()
            hours = stored.get("hours") if isinstance(stored, dict) else None
            for key, value in (hours if isinstance(hours, dict) else {}).items():
                try:
                    self._issued[int(key)] = float(value)
                except (TypeError, ValueError):
                    continue
            self._issued_loaded = True
        if not self._history_ready or self._limits_waiting:
            return
        begins, ends = now.timestamp(), (now + timedelta(days=2)).timestamp()
        for iso, wh in summary.wh_hours.items():
            hour = datetime.fromisoformat(iso).timestamp()
            if begins < hour <= ends:
                self._issued[int(hour)] = round(wh, 1)
        oldest = (now - timedelta(days=ISSUED_DAYS)).timestamp()
        self._issued = {hour: wh for hour, wh in self._issued.items() if hour >= oldest}
        if self._issued_saved_at is None or now - self._issued_saved_at >= ISSUED_SAVE_INTERVAL:
            self._issued_saved_at = now
            self._issued_store.async_delay_save(
                lambda: {"hours": {str(hour): wh for hour, wh in sorted(self._issued.items())}}, WEATHER_SAVE_DELAY_S
            )

    def wh_hours_with_past(self) -> Dict[str, float]:
        """The forecast by hour, the days gone by included, for the Energy dashboard (#74).

        A past hour shows what was forecast when it began. Before this was kept, and for hours Home Assistant
        missed altogether, the archive stands in: the forecast today's model would have made.
        """
        if self.data is None:
            return {}
        this_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        # The archive's energy rows and not its points: a point is an instant, a row the mean across its hour.
        out = {
            row["start"].astimezone(dt_util.UTC).isoformat(): row["mean"] * 1000.0
            for row in self._forecast_stat_rows.get(FORECAST_ENERGY_KEY, [])
        }
        out.update(self.data.summary.wh_hours)
        for hour, wh in self._issued.items():
            moment = dt_util.utc_from_timestamp(hour)
            if moment <= this_hour:
                out[moment.isoformat()] = wh
        return dict(sorted(out.items()))

    async def _today_trend(self, data, now, summary) -> TodayTrend:
        """Today's predicted total versus its frozen daily reference (default 06:00).

        The reference is captured once per day at the first refresh at/after the anchor hour and
        persisted, so it survives restarts; the trend is the current total minus that reference."""
        today_date = now.date().isoformat()
        current = summary.days[0].energy_kwh if summary.days else 0.0

        if not self._trend_loaded:
            stored = await self._trend_store.async_load() or {}
            self._trend_loaded = True
            # A store file is not something a user can go and repair, so anything unreadable in it
            # starts the day over rather than raising out of every refresh and failing the setup.
            try:
                if stored.get("date") and stored.get("captured_at"):
                    self._trend_ref = TrendReference(
                        date=str(stored["date"]),
                        kwh=float(stored["kwh"]),
                        captured_at=dt_util.parse_datetime(str(stored["captured_at"])),
                    )
            except (KeyError, TypeError, ValueError):
                _LOGGER.warning("Ignored an unreadable today-trend reference; today's trend starts over")
                self._trend_ref = None

        anchor = trend_anchor_hour_from_config(data)
        if (
            self._history_ready
            and not self._limits_waiting
            and should_capture(self._trend_ref, today_date, now, anchor)
        ):
            self._trend_ref = TrendReference(date=today_date, kwh=current, captured_at=dt_util.utcnow())
            await self._trend_store.async_save(
                {
                    "date": today_date,
                    "kwh": current,
                    "captured_at": self._trend_ref.captured_at.isoformat(),
                }
            )

        return compute_trend(self._trend_ref, current, today_date)

    @callback
    def write_weather_statistics(self, now: datetime, *, full: bool = False) -> None:
        """Copy the past weather hours into this integration's own long-term statistics.

        A refresh imports the hours added since the last write, plus the trailing window it always
        re-offers; the full 60-day backfill (install and self-heal after downtime) runs once at
        startup with ``full=True``. Only completed hours are written, the in-progress current hour is
        left out. The series belong to this integration rather than to the weather sensors (see
        archive.py), so nothing here depends on an entity being registered and the recorder never
        writes the same rows from its side.
        """
        weather = self.weather_series
        if weather is None:
            return

        # The series knows the past up to the moment it was fetched and no further. On a refresh that
        # reused an older series, the hours since are its forecast, not the observed record, and writing
        # them would also carry the mark past hours nobody has measured yet.
        known_until = min(now, self._weather_fetched_at) if self._weather_fetched_at is not None else now
        cutoff = known_until.replace(minute=0, second=0, microsecond=0)
        since = None if (full or self._last_weather_stat_hour is None) else self._last_weather_stat_hour
        newest: Optional[datetime] = None
        for field in WEATHER_FIELDS:
            rows = hourly_statistics(weather.times, getattr(weather, field.attr), cutoff, since=since)
            if not rows:
                continue
            newest = max(newest, rows[-1]["start"]) if newest else rows[-1]["start"]
            unit, name = _SERIES[field.key]
            metadata: StatisticMetaData = archive_metadata(
                external_statistic_id(self.entry.entry_id, field.key), unit, name
            )
            async_add_external_statistics(self.hass, metadata, rows)
        if newest is None:
            return
        # The mark follows the newest hour actually written, stops short of it by the trailing window
        # and never moves backwards (see ARCHIVE_RETRY_HOURS), so an hour the weather service has not
        # published yet is offered again on the next refresh instead of being left behind by the one
        # that has. Taken from the clock instead, a machine whose time runs ahead strands it in the
        # future and the archive then writes nothing at all until real time catches up.
        mark = newest - timedelta(hours=ARCHIVE_RETRY_HOURS)
        if self._last_weather_stat_hour is None or mark > self._last_weather_stat_hour:
            self._last_weather_stat_hour = mark

    def _compute_archive_points(self, now, weather, layout, lat, lon, cap, residual_map, analog_library):
        """Hourly predicted points over the past window [now - LEARN_DAYS, current hour).

        Runs the live model across the past at an hourly step (the cadence HA statistics keep),
        residual-corrected and analog-enriched like the live future points, so the archived curve carries
        the same learned ceiling as the live one. Feeds the statistics backfill and the detail websocket's
        past curve.
        """
        cutoff = now.replace(minute=0, second=0, microsecond=0)
        arch_start = cutoff - timedelta(days=LEARN_DAYS)
        points = build_forecast_series(
            weather,
            layout,
            lat,
            lon,
            inverter_max_w=cap,
            start=arch_start,
            end=cutoff,
            step_minutes=60,
            residual_map=residual_map,
        )
        return enrich_archive_points(points, analog_library, weather, lat, lon, hardware_power_limit_w(layout, cap))

    @callback
    def write_forecast_statistics(self) -> None:
        """Copy the predicted-production rows into this integration's own long-term statistics.

        Idempotent, and deliberately whole: the sixty-day window is rebuilt and re-imported rather
        than appended to, which backfills on install and closes any gap left by downtime. The write is
        an upsert, so re-offering an hour costs an update and never a duplicate. Runs at most once an
        hour, with the archive rebuild it follows, not on every refresh. Like the weather archive
        these are integration-owned series with no entity behind them, which is why they survived the
        removal of the two archive sensors.
        """
        rows_by_key = self._forecast_stat_rows
        if not rows_by_key:
            return

        for key in (FORECAST_POWER_KEY, FORECAST_ENERGY_KEY):
            rows = rows_by_key.get(key)
            if not rows:
                continue
            unit, name = _SERIES[key]
            metadata: StatisticMetaData = archive_metadata(external_statistic_id(self.entry.entry_id, key), unit, name)
            async_add_external_statistics(self.hass, metadata, rows)

    async def _build_residual_map(self, data, lat, lon, layout, cap, weather, now):
        """Learn the actual/model residual from the recorder's production history."""
        self._production_buckets = self._production_as_read = []
        self._production_history_read = False
        production_entity = learning_from_config(data)
        if not production_entity or not self._history_ready:
            return None

        learn_start = now - timedelta(days=LEARN_DAYS)
        try:
            production = await self._fetch_change_buckets(production_entity, learn_start, now)
        except Exception as err:  # noqa: BLE001 - learning is best-effort, forecast still renders
            _LOGGER.warning("Helios learning history fetch failed, forecast stays uncorrected: %s", err)
            return None
        self._production_history_read = True

        # Mark the hours the inverter was held back before anything learns from them (curtailment.py).
        production = await self._flag_curtailed(data, production, learn_start, now)
        self._production_as_read = production
        production = without_catch_ups(production, layout.total_kwp)
        self._production_buckets = production
        if not production:
            _LOGGER.warning(
                "Production history for %s is empty: the entity has no long-term sum statistics "
                "(pick a cumulative energy sensor in kWh, not a power sensor); learning is off and "
                "the reliability index stays capped until then",
                production_entity,
            )
            return None

        # The map build is pure CPU (walking the production buckets against the sky grid); run it in the
        # executor so it never blocks the event loop.
        return await self.hass.async_add_executor_job(
            build_sky_residual_map,
            SkyResidualInput(
                lat=lat,
                lon=lon,
                layout=layout,
                production=production,
                inverter_max_w=cap,
                cloud_times=[t.timestamp() * 1000.0 for t in weather.times],
                cloud=weather.cloud,
                shortwave=weather.shortwave,
                direct=weather.direct,
                diffuse=weather.diffuse,
                temp=weather.temp,
                wind=weather.wind,
                snowy=snowy_hours(weather, layout),
                now_ms=now.timestamp() * 1000.0,
            ),
        )

    async def _flag_curtailed(self, data, production, start, end) -> List[ProductionBucket]:
        """Flag the curtailed hours from what the config makes visible: the battery's hourly maximum state of
        charge against the inverter cap, and the optional curtailment entity's on periods. Best-effort: a
        history that cannot be read leaves the buckets unflagged rather than failing the learning."""
        if not production:
            return production
        soc_max_by_start_ms = None
        data = self._with_battery_entities(data)
        soc_entity = data.get(CONF_BATTERY_SOC_ENTITY) or None
        limits = grid_limits_from_config(data)
        battery = battery_from_config(data)
        cap = min(inverter_max_w_from_config(data), limits.ac_w if limits is not None else math.inf)
        limited_export = limits is not None and math.isfinite(limits.export_w)
        if soc_entity and (math.isfinite(cap) or limited_export):
            try:
                rows = await self._statistics(soc_entity, start, end, {"max"}, None)
                soc_max_by_start_ms = {r["start"] * 1000.0: float(r["max"]) for r in rows if r.get("max") is not None}
            except Exception as err:  # noqa: BLE001 - best-effort
                _LOGGER.debug("Battery state-of-charge history unavailable for curtailment detection: %s", err)
        on_intervals = None
        curtail_entity = curtailment_entity_from_config(data)
        if curtail_entity:
            try:
                changes = await get_instance(self.hass).async_add_executor_job(
                    partial(
                        history.state_changes_during_period,
                        self.hass,
                        start,
                        end,
                        curtail_entity,
                        no_attributes=True,
                        include_start_time_state=True,
                    )
                )
                states = [(st.last_updated.timestamp() * 1000.0, st.state) for st in changes.get(curtail_entity, [])]
                on_intervals = on_intervals_from_states(states, start.timestamp() * 1000.0, end.timestamp() * 1000.0)
            except Exception as err:  # noqa: BLE001 - best-effort
                _LOGGER.debug("Curtailment entity history unavailable: %s", err)
        exported = bought = moved = None
        has_battery = bool(soc_entity)
        if limited_export:
            sources = await self._energy_sources()
            if sources is not None:
                exported = await self._grid_kwh(sources.grid_export, start, end)
                bought = await self._grid_kwh(sources.grid_import, start, end)
                moved = await self._grid_kwh(sources.battery, start, end)
                has_battery = has_battery or bool(sources.battery)
        if soc_max_by_start_ms is None and not on_intervals and exported is None and bought is None:
            return production
        return flag_curtailed(
            production,
            soc_max_by_start_ms=soc_max_by_start_ms,
            cap_w=cap,
            on_intervals=on_intervals,
            # A battery told to stop at 80 % is full at 80 %.
            full_soc_pct=min(FULL_SOC_PCT, battery.max_soc_frac * 100.0 - 2.0) if battery is not None else FULL_SOC_PCT,
            export_limit_w=limits.export_w if limits is not None else None,
            export_kwh_by_start_ms=exported,
            import_kwh_by_start_ms=bought,
            has_battery=has_battery,
            battery_kwh_by_start_ms=moved,
        )

    async def _grid_kwh(self, stat_ids: List[str], start: datetime, end: datetime) -> Optional[Dict[float, float]]:
        """The energy these meters counted together, hour by hour, None when none of them answers."""
        total: Dict[float, float] = {}
        for stat_id in stat_ids:
            try:
                for bucket in await self._fetch_change_buckets(stat_id, start, end):
                    total[bucket.start_ms] = total.get(bucket.start_ms, 0.0) + bucket.kwh
            except Exception as err:  # noqa: BLE001 - best-effort, like every other curtailment signal
                _LOGGER.debug("Grid meter history unavailable for %s: %s", stat_id, err)
        return total or None

    async def _statistics(self, stat_id, start, end, types, units):
        result = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, end, {stat_id}, "hour", units, types
        )
        return result.get(stat_id, [])

    async def _fetch_change_buckets(self, stat_id, start, end) -> List[ProductionBucket]:
        rows = await self._statistics(stat_id, start, end, {"change"}, {"energy": "kWh"})
        return [
            ProductionBucket(start_ms=r["start"] * 1000.0, end_ms=r["end"] * 1000.0, kwh=r["change"])
            for r in rows
            if r.get("change") is not None
        ]
