"""Learned sky-residual correction.

Per (sun-azimuth, sun-altitude) cell, learns the ratio between what the home
actually produced and what the model predicted, over a rolling 60-day window,
recency-weighted. At forecast time the ratio replaces a flat scalar: forecast =
model x sky-ratio(sun position). A thin cell leans on the global mean ratio; too
little history returns None so the caller keeps the uncorrected forecast.

The learning describes the sky, not the hardware: an hour flagged as curtailed
(a full battery, a zero-export rule, a grid limit, see curtailment.py) whose
measurement fell short of the model is a censored sample (true production was
at least the measurement) and is left out, so the limits stay where the forecast
already applies them, forward, instead of being learned a second time as a low
ratio and applied on the days nothing is clipped.

Pure, no Home Assistant imports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional, Sequence

from .geometry import sun_position
from .power import PvLayout, WeatherSample, compute_pv_power_per_array
from .series import sample_series

# Learning window and cell grid.
LEARN_DAYS = 60
AZ_STEP_DEG = 10
ALT_STEP_DEG = 5
N_AZ = round(360 / AZ_STEP_DEG)  # 36
N_ALT = round(90 / ALT_STEP_DEG)  # 18

RECENCY_HALF_LIFE_MS = 30 * 24 * 3_600_000
CONF_W0 = 4
M_MIN = 0.2
M_MAX = 2.5
# An hour above this multiple of the nameplate did not come from the panels: a meter replaced or
# restored from an older backup files one enormous hour. The check-up warns the owner on the same
# threshold, reading it from here, so the guard and the warning cannot drift apart.
ABOVE_PANELS_RATIO = 1.3
MIN_TOTAL_WEIGHT = 3
MODEL_KWH_FLOOR = 0.05
LEARN_SUBSAMPLES = 4
SMOOTH_CONF_KEEP = 0.6
SMOOTH_NEIGHBOR_W = 0.6


@dataclass(frozen=True)
class ProductionBucket:
    """Hourly produced energy (recorder `change`)."""

    start_ms: float
    end_ms: float
    kwh: float
    # The inverter was held back this hour: the kWh is a lower bound, not what the sky allowed.
    curtailed: bool = False


@dataclass(frozen=True)
class SkyResidualMap:
    """Learned actual/model ratio + confidence per sky cell."""

    n_az: int
    n_alt: int
    m: List[float]
    conf: List[float]
    global_ratio: float
    total_weight: float
    visited_cells: int


@dataclass(frozen=True)
class SkyResidualInput:
    """Decoupled inputs so the build stays a pure function."""

    lat: float
    lon: float
    layout: PvLayout
    production: Optional[List[ProductionBucket]]
    inverter_max_w: float
    cloud_times: List[float]  # epoch ms, ascending
    cloud: List[Optional[float]]  # %, None where the model left an hour missing
    shortwave: List[float]
    direct: List[float]
    diffuse: List[float]
    temp: List[float]
    wind: List[float]
    now_ms: float
    # Hours a panel was under snow: what they produced says nothing of the sky.
    snowy: List[bool] = field(default_factory=list)


def _read(inp: SkyResidualInput, column: Sequence[Optional[float]], ms: float) -> Optional[float]:
    return sample_series((), column, ms, inp.cloud_times)


def _dt(ms: float) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)


def implausible_hour(kwh: float, start_ms: float, end_ms: float, total_kwp: float) -> bool:
    """Whether an hour is above anything the panels can physically deliver.

    The map aggregates ratios as a weighted mean, so one such hour drags the whole 60-day correction
    towards the ceiling, silently, for the two months it stays in the window. The negative side is
    refused on the same grounds; this is the other half of the same guard.
    """
    hours = (end_ms - start_ms) / 3_600_000.0
    if hours <= 0 or total_kwp <= 0:
        return False
    return kwh / hours > ABOVE_PANELS_RATIO * total_kwp


def without_catch_ups(production: List[ProductionBucket], total_kwp: float) -> List[ProductionBucket]:
    """The history without the hours where the meter was silent, then caught up.

    A meter read through a cloud service goes quiet for hours and then books everything at once. The catch-up is
    an hour no panel could deliver and was already refused; the silent hours before it were not, and
    taught that a bright sky gives nothing (#71). Both go. A silence that ends on an ordinary hour stays:
    nothing tells it from a night or a snowed-in roof.
    """
    out: List[ProductionBucket] = []
    for bucket in production:
        if implausible_hour(bucket.kwh, bucket.start_ms, bucket.end_ms, total_kwp):
            while out and out[-1].kwh == 0:
                out.pop()
            continue
        out.append(bucket)
    return out


def sample_sky_residual(sky_map: SkyResidualMap, az_deg: float, alt_deg: float) -> float:
    """Bilinear actual/model ratio at a sun position, confidence-blended."""
    g = sky_map.global_ratio
    if alt_deg <= 0:
        return g
    az = az_deg % 360
    alt = max(0.0, min(90 - 1e-3, alt_deg))

    f_az = az / AZ_STEP_DEG
    f_alt = alt / ALT_STEP_DEG
    az0 = math.floor(f_az)
    alt0 = math.floor(f_alt)
    d_az = f_az - az0
    d_alt = f_alt - alt0

    num = 0.0
    den = 0.0
    for i in (0, 1):
        for j in (0, 1):
            ai = (az0 + i) % sky_map.n_az
            aj = alt0 + j
            if aj < 0 or aj >= sky_map.n_alt:
                continue
            idx = aj * sky_map.n_az + ai
            cell_m = sky_map.conf[idx] * sky_map.m[idx] + (1 - sky_map.conf[idx]) * g
            w = (1 - d_az if i == 0 else d_az) * (1 - d_alt if j == 0 else d_alt)
            num += w * cell_m
            den += w
    return num / den if den > 0 else g


def capped_model_kwh(pcts: List[float], layout: PvLayout, k: float) -> float:
    """Per-array watts (share of ``k``), each clipped at its own inverter cap before summing, then
    converted to kWh. Mirrors forecast.py's per-array-cap-then-sum shape. The entry-level cap is not
    applied here: callers add it around this result, the way forecast.py clips the summed watts."""
    orientations = layout.orientations
    if not orientations or len(pcts) != len(orientations):
        return max(0.0, pcts[0] * k) / 1000.0
    total_w = 0.0
    for i, pct_i in enumerate(pcts):
        watts = pct_i * layout.shares[i] * k
        cap = layout.caps[i] if i < len(layout.caps) else math.inf
        total_w += min(cap, max(0.0, watts))
    return total_w / 1000.0


def build_sky_residual_map(inp: SkyResidualInput) -> Optional[SkyResidualMap]:
    """Build the residual map from the production + weather history, or None."""
    k = inp.layout.total_kwp * 10.0
    if k <= 0:
        return None
    if not inp.production:
        return None
    if not inp.cloud_times:
        return None

    sum_w = [0.0] * (N_AZ * N_ALT)
    sum_wr = [0.0] * (N_AZ * N_ALT)
    global_sum_w = 0.0
    global_sum_wr = 0.0

    for bucket in inp.production:
        kwh = bucket.kwh
        if not math.isfinite(kwh) or kwh < 0:
            continue
        if implausible_hour(kwh, bucket.start_ms, bucket.end_ms, inp.layout.total_kwp):
            continue
        mid = (bucket.start_ms + bucket.end_ms) / 2
        sun = sun_position(_dt(mid), inp.lat, inp.lon)
        if sun.altitude <= 0:
            continue

        ci = _nearest_cloud_idx(inp.cloud_times, mid)
        if 0 <= ci < len(inp.snowy) and inp.snowy[ci]:
            continue
        cloud = _clamp_pct(_read(inp, inp.cloud, mid))

        w_sum_kwh = 0.0
        w_n = 0
        for s in range(LEARN_SUBSAMPLES):
            sub_t = bucket.start_ms + (s + 0.5) * (bucket.end_ms - bucket.start_ms) / LEARN_SUBSAMPLES
            moment = _dt(sub_t)
            if sun_position(moment, inp.lat, inp.lon).altitude <= 0:
                continue
            # The weather of that instant, as the forecast reads it. The value at the top of the hour stood
            # for all of it, which lagged the sun by half an hour: too little light every morning, too much every
            # evening, and the map learned the opposite of both.
            sample = WeatherSample(
                cloud=_clamp_pct(_read(inp, inp.cloud, sub_t)),
                ghi=_read(inp, inp.shortwave, sub_t),
                direct=_read(inp, inp.direct, sub_t),
                diffuse=_read(inp, inp.diffuse, sub_t),
                temp=_read(inp, inp.temp, sub_t),
                wind=_read(inp, inp.wind, sub_t),
            )
            pcts = compute_pv_power_per_array(moment, inp.lat, inp.lon, sample, inp.layout)
            # The entry-level cap on top of the per-array ones, exactly as the forecast path applies
            # them. Left off, a DC-oversized array teaches the map that the sky is dimmer than it is
            # around noon, and the map then takes that off every cloudy hour that never clips.
            w_sum_kwh += min(inp.inverter_max_w, capped_model_kwh(pcts, inp.layout, k) * 1000.0) / 1000.0
            w_n += 1
        if w_n == 0:
            continue
        # Over the whole bucket, night subsamples included: the meter measured the whole hour, so
        # dividing by the sun-up count alone would compare two different quantities and drag every
        # hour that straddles sunrise or sunset.
        model_kwh = w_sum_kwh / LEARN_SUBSAMPLES
        if model_kwh < MODEL_KWH_FLOOR:
            continue

        # Right-censored: the inverter, not the sky, set this hour's figure, and it sits below the model.
        # When the measurement is at or above the model the bound is not binding and the hour is kept.
        if bucket.curtailed and kwh < model_kwh:
            continue

        ratio = kwh / model_kwh
        if not math.isfinite(ratio) or ratio < 0:
            continue

        age_ms = max(0.0, inp.now_ms - mid)
        recency = math.pow(0.5, age_ms / RECENCY_HALF_LIFE_MS)
        clear = max(0.1, 1 - cloud / 100)
        w = recency * clear
        if w <= 0:
            continue

        az_idx = min(N_AZ - 1, max(0, math.floor(((sun.azimuth % 360 + 360) % 360) / AZ_STEP_DEG)))
        alt_idx = min(N_ALT - 1, max(0, math.floor(sun.altitude / ALT_STEP_DEG)))
        idx = alt_idx * N_AZ + az_idx

        sum_w[idx] += w
        sum_wr[idx] += w * ratio
        # The global fallback is weighted by the hour's energy on top of that, so it says what the
        # installation does over a day rather than over a list of hours. Counted one for one, the
        # many small hours around sunrise outweigh the few that carry the production.
        gw = w * model_kwh
        global_sum_w += gw
        global_sum_wr += gw * ratio

    if global_sum_w < MIN_TOTAL_WEIGHT:
        return None
    global_ratio = max(M_MIN, min(M_MAX, global_sum_wr / global_sum_w))
    if not (global_ratio > 0):
        return None

    m = [global_ratio] * (N_AZ * N_ALT)
    conf = [0.0] * (N_AZ * N_ALT)
    visited = 0
    for i in range(len(m)):
        if sum_w[i] <= 0:
            continue
        m[i] = max(M_MIN, min(M_MAX, sum_wr[i] / sum_w[i]))
        conf[i] = 1 - math.exp(-sum_w[i] / CONF_W0)
        visited += 1

    m_s = list(m)
    conf_s = list(conf)
    for aj in range(N_ALT):
        for ai in range(N_AZ):
            idx = aj * N_AZ + ai
            self_conf = conf[idx]
            if self_conf >= SMOOTH_CONF_KEEP:
                continue
            num = 0.0
            den = 0.0
            best_nb_conf = 0.0
            for d_alt in (-1, 0, 1):
                nj = aj + d_alt
                if nj < 0 or nj >= N_ALT:
                    continue
                for d_az in (-1, 0, 1):
                    if d_alt == 0 and d_az == 0:
                        continue
                    ni = (ai + d_az + N_AZ) % N_AZ
                    n_idx = nj * N_AZ + ni
                    c = conf[n_idx]
                    num += c * m[n_idx]
                    den += c
                    if c > best_nb_conf:
                        best_nb_conf = c
            if den <= 0 or best_nb_conf <= 0:
                continue
            nb_m = num / den
            nb_pull = SMOOTH_NEIGHBOR_W * best_nb_conf
            m_s[idx] = (self_conf * m[idx] + nb_pull * nb_m) / (self_conf + nb_pull)
            conf_s[idx] = min(1.0, self_conf + nb_pull)

    return SkyResidualMap(
        n_az=N_AZ,
        n_alt=N_ALT,
        m=m_s,
        conf=conf_s,
        global_ratio=global_ratio,
        total_weight=global_sum_w,
        visited_cells=visited,
    )


def _nearest_cloud_idx(times: List[float], t_ms: float) -> int:
    """Index of the nearest sample by time; ``times`` is ascending, so the scan stops once past ``t_ms`` and diverging."""
    if not times:
        return -1
    best = 0
    best_dt = math.inf
    for i in range(len(times)):
        dt = abs(times[i] - t_ms)
        if dt < best_dt:
            best_dt = dt
            best = i
        elif times[i] > t_ms and dt > best_dt:
            break
    return best


def _clamp_pct(v: Optional[float]) -> float:
    # Open-Meteo can leave a cloud hour missing (None); treat it, and any non-finite value, as 0 %
    # (clear), matching the caller's fallback when no cloud sample is in range.
    return max(0.0, min(100.0, v)) if (v is not None and math.isfinite(v)) else 0.0
