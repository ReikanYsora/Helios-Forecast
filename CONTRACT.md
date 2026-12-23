# Data contract: Helios Solar Forecast

> Status: FROZEN (2026-06-11). This is the agreed interface between the
> integration and the Helios card. The model is ported against this schema;
> any change from here is a deliberate revision, not a moving target.
>
> Revision (2026-06-27): the config model moved from one entry holding several
> panel arrays to one entry per panel line. Every output surface is unchanged;
> only the configuration shape (section 5) and its scoping changed. Superseded
> by the 2026-09-05 revision below: an entry holds one or more lines again.
>
> Revision (2026-07-24): a panel line can carry an optional **per-line inverter cap**
> in addition to the entry-level cap (section 5). Output surfaces are unchanged.
>
> Revision (2026-08-12): automation-facing additions that do **not** change the
> card interface (sections 1 to 4 unchanged). (a) The full forecast series is
> also available to automations: a `helios_forecast.get_forecast` service and a
> `forecast` attribute on `power_now` (section 2), in addition to the card's
> WebSocket series (section 3). (b) An optional **battery state-of-charge
> projection** adds a `predicted_battery_soc` sensor and a
> `helios_forecast.get_battery_soc_forecast` service (section 2), driven by a new
> battery config block (section 5).
>
> Revision (2026-08-22): documentation correction, no interface change. Section 3
> described `helios_forecast/series` as future-only; it has always also served an
> hourly past archive, and the card has always requested it with `start` reaching
> into the past when its active period does.
>
> Revision (2026-08-22): the battery SoC projection's horizon widened from **24 h to
> 48 h** (section 2). A 24 h window cut the curve off partway through the following
> day, before its solar recovery showed. Shape unchanged (`[{datetime, soc}]`), only
> the count of points grows.
>
> Revision (2026-08-31): a panel line can carry an optional **per-line coordinate
> override** (latitude/longitude), the same optional-with-entry-level-fallback shape
> as the per-line inverter cap (section 5). Output surfaces are unchanged.
>
> Revision (2026-09-05): (a) an entry holds **one or more panel lines** (section 5):
> lines share the entry's production sensor and inverter cap, the model sums them by
> kWp share, each keeps its own orientation, optional cap and optional coordinates.
> (b) A second WebSocket command, `helios_forecast/layout` (section 3b), hands the
> card the lines' geometry. (c) The battery projection's low and high points are
> entities of their own (section 2). (d) The learning leaves curtailed hours out
> (section 5), detected from the SoC sensor and the inverter cap or from an optional
> curtailment signal entity. (e) The series split between archive and live points
> is documented as implemented (section 3).
>
> Revision (2026-09-06): (a) the integration **checks its own configuration**
> (section 5) and publishes each problem as a Home Assistant repair issue; no
> output surface changes, a wrong configuration simply says so where the user can
> see it. (b) `predicted_battery_soc` gains a `consumption_coverage` attribute
> (section 2), and the consumption profile behind the projection is built only from
> the hours every sparse Energy-dashboard source covers (section 5). (c) The analog
> stage of the learning reads ratios to the physical model rather than watts
> (section 5); same surfaces, same shapes. (d) A diagnostics download is offered on
> the integration's page.
>
> Revision (2026-09-08): the largest change since the freeze. (a) The nine archived
> series move from entity ids to ids the integration owns, and gain a section of
> their own (section 2b): a series written from here must never be one the recorder
> also compiles. (b) `predicted_power` and `predicted_energy` are **removed** from
> section 2; they existed only to give that archive an entity to be named after, and
> their live values duplicated `power_now` and `energy_this_hour`. (c) The seven
> weather sensors lose their `state_class` for the same reason, and each carries a
> `forecast` attribute (section 2). (d) Home Assistant **2025.11** is the minimum:
> the archived metadata carries a unit class the recorder only stores from there.

> Revision (2026-10-20): clarify elapsed-time intervals on clock-change days
> (section 2). Field names, units, output surfaces and the card API are unchanged.
>
> Revision (2026-12-23), for 2026.12.0. Additions only: nothing the card or an automation reads
> changes name, unit or shape. (a) `wh_hours` reaches back over the past days (section 1). (b) Each
> `energy_day_N` carries its hours and its low and high as attributes, and an installation with a
> configured limit gets sensors for what is held back (section 2). (c) A detail point carries
> `pv_potential_w` when a limit holds it (section 3). (d) An HTTP endpoint serves the curve to evcc
> (section 3c). (e) New optional configuration: limits, battery entities and schedules, horizon profile,
> lines in series (section 5). (f) The learning compares hours on the light announced rather than on the
> cloud cover, and the model accounts for what a low sun loses (section 5). (g) The entity names of
> section 2 are corrected: several gave the internal key instead of the entity id.

The integration owns one **config entry per installation**, holding one or more
**panel lines** (a group of co-oriented panels each). Every surface below is scoped
to that entry: one device, one entity set and one detail series per entry, summing
its lines.

---

## How the card consumes the forecast: optional, two layers

The card no longer computes the forecast. The forecast is **entirely optional**:
with none configured in Home Assistant the card simply shows **no forecast curve
and no forecast label**, and everything else (map, sun, weather, live PV /
battery / grid chips, past curves) works exactly as before. No error, no nag.

When a forecast IS configured, the card reads it from Home Assistant in two
layers, so users can run it with whatever forecast they like:

- **Baseline (any provider).** The card reads Home Assistant's standard
  solar-production-forecast surface, the same hourly `wh_hours` the official
  Energy dashboard reads from its configured solar forecast sources. This works
  with **any** provider the user picked: Forecast.Solar, Solcast, or
  Helios-Forecast. It is what makes "use the card with the forecast of your
  choice" true.
- **Enhanced detail (Helios-Forecast only).** When this integration is installed
  and selected, the card additionally reads its richer series (sub-hourly, raw
  vs corrected band) for full-fidelity visuals. Falls back to the baseline curve
  when absent.

The card keeps its own weather (cloud overlay, sun-arc colouring, irradiance
chip) on its existing Open-Meteo path. Only the forecast moves out.

---

## 1. Energy dashboard provider (native HA): what Helios-Forecast exposes

The integration ships an `energy.py` platform exposing:

```python
async def async_get_solar_forecast(hass, config_entry_id) -> dict:
    return {"wh_hours": {"2026-06-11T12:00:00+00:00": 3120, ...}}
```

- The user selects this integration's entry as the solar forecast source in the
  Energy dashboard's solar settings.
- `wh_hours` is hourly predicted production in **watt-hours**, residual-corrected,
  keyed by UTC hour. Horizon: the full 7-day compute; the Energy dashboard renders
  the near-term (today / tomorrow) it needs.
- It also covers the **days gone by**, up to 90, so a past day shows its forecast next to what was
  made. A past hour holds what was forecast when it began, kept from one refresh to the next. Hours
  from before 2026.12.0, or that Home Assistant missed altogether, come from the archive of section 2b
  (60 days): the forecast today's model would have made.
- This is the surface that lands the forecast in the **official Energy dashboard**,
  AND the surface the card's baseline layer reads (provider-agnostic: it is HA's
  own, not a Helios-only entity).

## 2. Sensors: first-class output for automations

A proper, recorder-friendly entity set, grouped under one device per config
entry. This is a primary deliverable, not a side effect: the integration is
useful **on its own** (automations, history graphs, the Energy dashboard) with
or without the Helios card, and exposing entities for automations is a very
frequently requested feature. The set mirrors what Forecast.Solar / Solcast
users expect, so people switch over without relearning, and **every value is
residual-corrected**, so it tracks the site's real behaviour better than a raw
model. The card does not depend on these entity names for its baseline layer.

Only the everyday values are **enabled by default** (`power_now`, `energy_today_remaining`,
`energy_day_1` = today, `energy_day_2` = tomorrow, `forecast_reliability`, the seven weather
sensors, `predicted_battery_state_of_charge` when the battery block is configured, and
`power_held_back_now` / `energy_held_back_today` when a limit is). The rest
of the set below is registered but
**disabled by default**, so the recorder stays lean and each user enables the entities
they actually automate on; enabling one later never loses its history.

Days are numbered uniformly, **`day_1` = today** through **`day_7` = J+6**.

The ids below are those Home Assistant gives an entry named *Helios Forecast*; the first part follows the
name of yours.

Power, now / next hour:

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_power_now` | predicted PV power now, **W** | `device_class: power`, `state_class: measurement` |
| `sensor.helios_forecast_power_now_low` | analog P10 (low-bound) power now, **W** | disabled by default; `null` until the analog support is solid enough to publish a band, which on an installation with no production history is always, night included; **0** at night once there is a band |
| `sensor.helios_forecast_power_now_high` | analog P90 (high-bound) power now, **W** | disabled by default; `null` until the analog support is solid enough to publish a band, which on an installation with no production history is always, night included; **0** at night once there is a band |
| `sensor.helios_forecast_power_next_hour` | predicted average power over the next hour, **W** | |

Peak, per day over the 7-day horizon:

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_peak_power_day_1` to `_day_7` | predicted peak power for day N, **W** | one entity per day, day 1 = today |
| `sensor.helios_forecast_peak_time_day_1` to `_day_7` | clock time of day N's peak | `device_class: timestamp`, one per day |

Energy, daily totals over the 7-day horizon:

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_energy_day_1` to `_day_7` | predicted daily total, **kWh** | `device_class: energy` (no `state_class`: a forecast, not a metered total), one per day. Attributes, kept off the recorder for the list: `hours` (`[{datetime, hour, kwh, p10_kwh, p90_kwh}]`), the day's own `p10_kwh` and `p90_kwh` (about eight days in ten end up between them; `null` until the band is learned), and `lost_kwh` when a limit is configured |
| `sensor.helios_forecast_energy_today_remaining` | predicted production left today, **kWh** | the one exception to day numbering, "remaining" only applies to today; drives "run the dishwasher if enough sun left" automations; **0** once the day's forecast is exhausted (from ~23:45 local at the default step), not `unknown` |

Energy, intraday:

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_energy_this_hour` | predicted production this hour, **kWh** | |
| `sensor.helios_forecast_energy_next_hour` | predicted production next hour, **kWh** | |

Held back, only when a limit of section 5 is configured:

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_power_held_back_now` | what the installation has no room for right now, **W** | `device_class: power`, `state_class: measurement` |
| `sensor.helios_forecast_energy_held_back_today` | the same over the day, **kWh** | the hours gone by count when the meters showed the installation at its limit |
| `sensor.helios_forecast_energy_held_back_tomorrow` | the same for tomorrow, **kWh** | disabled by default |

There is **no `predicted_power` / `predicted_energy` entity**. Both existed only to
anchor the predicted-production archive to an entity id, and were removed in 2026.9.5
along with that anchoring (section 2b). Their live value duplicated `power_now` and
`energy_this_hour`; a dashboard that showed them uses those instead.

Forecast quality:

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_forecast_reliability` | forecast reliability, **0..100 %** | `state_class: measurement`. Blends learning maturity, recent predicted-vs-actual skill and today's cloud predictability. Attributes: `data_maturity`, `recent_skill`, `today_predictability`, `days_learned`, and a per-horizon-day `per_day` list (chart-style, kept off the recorder). |
| `sensor.helios_forecast_today_forecast_trend` | how much today's predicted total has moved since its frozen daily reference, signed **kWh** | `state_class: measurement`, disabled by default. Positive when the day now looks better than at the reference, negative when worse. Attributes: `reference_kwh`, `reference_time`, `current_kwh`, `direction`. The reference hour is a config knob (section 5). |

Battery state of charge (2026.9.0, only when the battery block in section 5 is configured):

| Entity | State | Notes |
|---|---|---|
| `sensor.helios_forecast_predicted_battery_state_of_charge` | near-term projected SoC, **0..100 %** | `device_class: battery`, `state_class: measurement`. The whole 48 h curve rides as a `forecast` attribute (`[{datetime, soc}]`, kept off the recorder), with the low and high over that window (`min_soc` / `max_soc` + times), the forecast `reliability`, and `consumption_coverage` (`{statistic_id: share 0..1}`, the share of the learn window each Energy-dashboard source had data for). Created only when the battery feature is on. |
| `sensor.helios_forecast_battery_minimum_state_of_charge` / `_battery_maximum_state_of_charge` | the projection's lowest / highest SoC over the 48 h window, **%** | `device_class: battery`, `state_class: measurement`, disabled by default, created with the SoC sensor; `unknown` while there is no projection |
| `sensor.helios_forecast_battery_minimum_state_of_charge_time` / `_battery_maximum_state_of_charge_time` | when that low / high is reached | `device_class: timestamp`, disabled by default, same lifecycle |

Weather (one sensor per Open-Meteo variable the model reads, enabled by default, showing the
current hour). They carry **no `state_class`**, deliberately: their history is the archive of
section 2b, which the integration writes itself, and a series written from here must never be one
the recorder also compiles.

| Entity | State |
|---|---|
| `sensor.helios_forecast_cloud_cover` | effective cloud cover, **%** |
| `sensor.helios_forecast_global_irradiance` / `_direct_irradiance` / `_diffuse_irradiance` | horizontal irradiance, **W/m2** |
| `sensor.helios_forecast_temperature` | **°C** |
| `sensor.helios_forecast_wind_speed` | **km/h** |
| `sensor.helios_forecast_snow_depth` | **m** |

Each of these also carries a `forecast` attribute: the forward-looking hourly series
for that variable, as `{"datetime": <local ISO>, "<key>": <value>}` entries from local
midnight today, mirroring the power sensor's own attribute so the two chart together.

The forecast curve and the SoC curve are also exposed as **response services** for
automations (the recommended path over scraping an attribute):

| Service | Returns |
|---|---|
| `helios_forecast.get_forecast` | `{ forecast: [{datetime, watts, p10, p90}] }`: the production curve, today onward |
| `helios_forecast.get_battery_soc_forecast` | `{ forecast: [{datetime, soc}] }`: the projected SoC, next 48 h |

Both take an optional `config_entry_id` (needed only with several installations).
The SoC projection **predicts, it never commands**: it exposes the curve and leaves
the charge decision to the user's own automation.

All PV values are residual-corrected. A raw (pre-correction) variant is not exposed
as entities to keep the set clean; the raw curve stays available to the card via
the detail series in section 3.

**Intervals.** The sub-hourly forecast advances in real elapsed time. A local
clock-change day therefore has 92 or 100 quarter-hour intervals instead of 96;
the repeated autumn hour retains both UTC offsets. Field names, units and
calendar-day boundaries are unchanged.

**Horizon.** The integration computes a 7-day forecast and every per-day entity
(energy AND peak) covers `day_1` (today) through `day_7` (J+6). Days beyond ~J+2
are inherently low-confidence for solar (cloud predictability collapses), to be
stated plainly in the docs. The Helios card's visible window is unchanged: **J-2
to J+2**, exactly as today; the extra forecast days live only in the entities.

## 2b. Long-term statistics: the archive the integration owns

Two things the integration knows are worth keeping far longer than the source will
serve them: the **past weather** (Open-Meteo only serves a rolling 60-day window) and
the **past prediction** (what the model said for an hour that has since happened,
which is what the card draws behind today). Both are written into Home Assistant's
long-term statistics, which are never purged.

They are written as **statistics of this integration**, not of an entity:

| Statistic id | Series | Unit |
|---|---|---|
| `helios_forecast:<entry_id>_cloud_cover` | effective cloud cover | % |
| `helios_forecast:<entry_id>_ghi` / `_direct` / `_diffuse` | horizontal irradiance | W/m2 |
| `helios_forecast:<entry_id>_temperature` | temperature | °C |
| `helios_forecast:<entry_id>_wind_speed` | wind speed | km/h |
| `helios_forecast:<entry_id>_snow_depth` | snow depth | m |
| `helios_forecast:<entry_id>_predicted_power` | predicted PV power | W |
| `helios_forecast:<entry_id>_predicted_energy` | predicted energy for the hour | kWh |

`<entry_id>` is the config entry's id, lowercased, so several installations in one
Home Assistant never collide. Each series carries a readable name in its metadata,
which is what the interface shows: there is no entity behind it to borrow one from.

**Why not an entity id.** A statistic named after an entity belongs to the recorder,
which compiles it from that entity's state every hour on its own schedule. Writing to
it from the integration as well puts two writers on the same `(series, hour)` unique
index. A collision there does not fail our write alone: it rolls back the recorder's
**entire** hourly compile, so every other integration on the machine silently loses
that hour of history. An integration-owned id has exactly one writer by construction.

**One-time move.** Installations before 2026.9.5 hold this history under entity ids.

It runs once Home Assistant has finished starting, as a background task, and never
during setup: the recorder waits for that same event before it processes its queue,
so a setup that waits on a recorder write waits on a start that is waiting on it, and
Home Assistant cancels the entry after five minutes of that.

Only a series the recorder owns is moved, which is one held under an entity id with
`source: "recorder"`. Every hour read from it is copied onto the new id and then read
back there by its own start time, and the old series is deleted only once every one
of them answers. The check is on the hours and not on how many there are: the new id
is already being filled by the integration's own backfill by then, so a count could
be satisfied by hours the move never wrote. A series stored in a unit that cannot be
converted into the one the archive uses is left exactly where it is, with an error in
the log, rather than having its values relabelled.

The move runs on **every** setup rather than behind a one-time marker, so an
installation that skips a version, or is restored from an older backup, is repaired
all the same; once there is nothing left to move it costs one metadata read.
Short-term (5-minute) statistics are not carried over: integration-owned series are
hourly by design in Home Assistant.

Deleting the config entry clears these nine series. Nothing in Home Assistant could
do it afterwards: its statistics validation only inspects series carrying an entity
id, which is the same property that keeps the recorder off them.

## 3. Enhanced detail series (Helios-Forecast only): WebSocket API

The premium layer. A dense, raw + corrected curve, more than belongs in a state
attribute. Travels over a WebSocket command, the same mechanism the card already
uses to pull recorder statistics. The card uses it only when present, otherwise
it stays on the baseline `wh_hours` curve.

**Command:** `helios_forecast/series`

**Params:** `entry_id` (required), `start` and `end` (optional ISO instants with a UTC
offset; without one the call fails with `invalid_format`), `resolution_min` (optional;
the integration resamples server-side only when it is coarser than the native step,
and a resampled bucket carries `ghi` and `cloud` as `null`). An entry with no forecast
yet answers `not_found`.

**Returns:**

```jsonc
{
  "points": [
    { "t": "2026-06-11T12:00:00+00:00",
      "pv_w": 3120,        // residual-corrected predicted power (the curve drawn)
      "pv_raw_w": 3340,    // pre-correction (the card's forecast vs forecastRaw)
      "pv_p10": 2650,      // analog P10/P90 uncertainty band (null until learning is solid)
      "pv_p90": 3450,
      "ghi": 610,          // global horizontal irradiance at this bucket, W/m2
      "cloud": 32,         // cloud cover at this bucket, %
      "pv_potential_w": 4100 }  // only when a configured limit holds pv_w: what the sun offers
  ],
  "daily": [
    { "date": "2026-06-11", "kwh": 21.4, "kwh_raw": 22.9 }
  ]
}
```

- Not future only: `points` also carries an **hourly past archive** (back to
  `now - LEARN_DAYS`), the same model re-run against the real historical weather,
  residual-corrected against recorded production, and analog-enriched exactly
  like the live forecast's future points (the ceiling that reins the physical
  model back down to what the site has actually produced under similar
  conditions applies here too, not just going forward). `start`/`end` bound the
  full range, past and future, in one call. **Past actuals are unchanged
  regardless**: the card's own production curve keeps reading them straight
  from the recorder `change` series, this archive only backs the *predicted*
  curve.
- Three stretches, in order: the hourly archive through the end of its last hour,
  then a clamped copy of today's elapsed stretch (the live points before now, given
  the archive's analog clamp), then the live points from now on. The live series'
  own elapsed points are never served: they are deliberately left unclamped (a past
  point there means "what the forecast said at the time") and would read as a
  nameplate plateau next to the archive.
- Hourly for the archive, sub-hourly from the end of the archive's last hour onward,
  so the short shadow dips the residual map carves (a tree clipping production for
  half an hour) survive resampling on what matters most. This is the fidelity the
  hourly baseline `wh_hours` cannot carry either way.
- The archive rebuilds once an hour (see `coordinator._last_archive_hour`), on a
  dedicated listener that fires right after the hour rolls over rather than on the
  next 30-minute refresh.

## 3b. Array layout (Helios-Forecast only): WebSocket API

The lines of an entry as geometry, for the card's array markers (one tile per line
in the scene, turned to its azimuth and tilt, at its own position).

**Command:** `helios_forecast/layout`

**Params:** `entry_id` (required). An unknown entry answers `not_found`.

**Returns:**

```jsonc
{
  "lines": [
    { "index": 0,
      "azimuth": 180,      // degrees clockwise from north
      "tilt": 30,          // degrees from horizontal
      "tracker": null,     // null = fixed, else the tracker kind string
      "share": 0.6,        // share of the entry's kWp (null when no kWp is usable)
      "kwp": 4.5,          // null when the entry has no usable kWp
      "lat": 48.0005,      // the line's own coordinates, null when it has none
      "lon": 2.0007 }      // (the consumer then falls back to `home`)
  ],
  "home": { "lat": 48.0, "lon": 2.0 }   // the entry's resolved location
}
```

## 3c. The curve over HTTP, for evcc

`GET /api/helios_forecast/evcc`, behind Home Assistant's own authentication (a long-lived access token in an
`Authorization: Bearer` header). Answers a JSON array of `{"start", "end", "value"}`: watts, from the quarter of an
hour in progress to the end of the horizon, instants in UTC as `2026-12-23T12:00:00Z`. It is the format evcc documents
for a custom solar forecast. `?entry_id=` picks an installation; without it and with several, the answer is a 400 that
lists them.

## 4. What the card leaves to the integration

- No more forecast computation: no clear-sky / transposition math, no
  client-side residual learning, no 60-day history + SoC fetch, no Open-Meteo
  fetches for the forecast (GTI, direct / diffuse, snow).
- When a forecast is configured: it reads HA's standard solar forecast for the
  baseline, and Helios-Forecast's detail series when present.
- When no forecast is configured: it draws no forecast curve and no forecast
  label, and is otherwise unchanged. The forecast is never required.
- Unchanged: weather visuals on Open-Meteo, and past actuals on the recorder
  `change` series.

## 5. Config that moves into the integration (config flow)

The card no longer carries these; they are Helios-Forecast's config entry. An
entry describes one installation: one or more panel lines, each with its own
orientation.

- Panel line geometry: `tilt`, `azimuth`, `kwp`, tracker type, an optional per-line
  inverter cap (kW) that clips that line before the lines are summed, and an optional
  per-line coordinate override (latitude/longitude) for a line mounted somewhere other
  than the entry's own location. A line can also carry a **horizon profile** (obstacle heights in degrees,
  evenly spaced clockwise from north, 24 to 720 values), which shades its direct light, and be marked as
  **wired in series with the line before it**: the lines of one string all deliver what the least lit does.
- Location (defaults to the HA home), optional per entry.
- Inverter max kW (optional clip) at the entry level, bounding the combined output of all
  lines.
- The PV production sensor that drives the learned correction. It must be a
  cumulative energy sensor (kWh, Wh or MWh) carrying long-term sum
  statistics: the learning
  reads hourly `change` rows from the recorder, which a power (W) sensor does not
  have. The learning has two stages: a sky-residual map (the actual/model ratio per
  sun position, over 60 days, recency-weighted) and an analog ensemble, which since
  2026.9.3 stores each past hour as the ratio of its production to the physical
  model of that hour and applies the median ratio of the nearest analogs to today's
  physics, so that the geometry difference between an analog and the hour being
  forecast stays the physics' business. Since 2026.12.0 the nearest are found by the sun's position, by the
  light the weather announces as a share of a cloudless sky's, and by the temperature, the recent weeks
  counting more; and the physics itself carries what a low sun loses to horizon and haze on a typical roof. Curtailed hours are excluded from the learning as right-censored (their
  kWh is a lower bound, not what the sky allowed): from the sky-residual map when
  they fall short of the model, from the analog library altogether. An hour counts
  as curtailed when the battery's hourly maximum state of charge is at 98 % or more
  while the measured average power sits at 92 % or more of the entry-level inverter
  cap (both from the existing config), when the curtailment signal below is on
  for at least half the hour, or when an export limit is configured and the grid meters show the hour at it.
- **Limits (2026.12.0, optional).** A **grid export limit** (kW, 0 included) and an **inverter AC limit** (kW). With
  either set, `pv_w` and everything derived from it is held to what the house, the battery and the grid can take, step
  by step along the battery projection; the band follows. The benchmark and the learning keep reading the forecast from
  before the limits. Without a consumption profile (no Energy dashboard), or with a battery in
  the Energy dashboard that is not configured here, the limits are not applied.
- **Curtailment signal (optional):** a binary sensor, input boolean or switch that
  is on while the inverter is held back for a reason the sky cannot explain (zero
  export, a grid limit). Its hours are excluded from the learning as above.
- Today-trend reference hour: the local hour at which today's outlook reference
  is frozen.
- **Check-up (2026.9.3).** Every field above, every entity it names and the data
  they yield are verified at startup and after every refresh (`checkup.py`), and
  each problem is published as a Home Assistant repair issue under the
  `helios_forecast` domain, keyed `{entry_id}_{problem}`, with the value at fault
  as translation placeholders; it is retired the moment the problem is gone.
  Repairs are the only surface: the entry stays loaded, the forecast keeps running,
  and no entity changes state or shape because of a finding. A diagnostics download
  (the configuration with coordinates rounded to a tenth of a degree, the problem list, learning and consumption
  counts, the reliability index, and since 2026.12.0 what the learning is worth against the bare physics) is offered on the integration's page.
- **Battery SoC projection (2026.9.0, optional).** A separate block, off unless
  both the usable **capacity (kWh)** and a live **state-of-charge sensor (%)** are
  set; the reserve (min SoC %), round-trip efficiency (%) and charge / discharge
  power caps (kW) are optional. The SoC sensor is the projection's starting point
  and feeds the curtailment detection above; it is never a cutoff. Since 2026.12.0 a **highest level** can be set,
  the capacity, the reserve and that level can each be read from an entity, and two **schedule** helpers can name the
  hours of forced charge and forced discharge. Home consumption
  for the projection is **not** configured here: it is derived from the Home
  Assistant Energy dashboard (solar + grid import - export + battery discharge -
  charge), averaged into a per-weekday-hour profile from recorder history.

---

## Settled decisions

- **Enhanced-series transport:** the WebSocket command in section 3. It scales, does not
  bloat the recorder, and matches how the card already talks to HA. A state
  attribute was rejected (recorder bloat, attribute size limits at sub-hourly
  over several days).
- **Weather scope:** weather stays in the card on its own Open-Meteo path. Only
  the forecast moves out.
- **Card requirement:** none. The forecast is optional; with none configured the
  card shows no forecast curve and no forecast label, and is otherwise unchanged.
- **Archived statistics are the integration's, never an entity's** (section 2b).
  No entity this integration creates may carry a `state_class` on a key the
  archive also writes: that hands the same series to two writers, and Home
  Assistant answers a collision by rolling back its whole hourly compile, which
  costs every other integration on the machine that hour of history. Anything
  worth keeping beyond what an entity's own state gives goes to
  `helios_forecast:<entry_id>_<series>`.
