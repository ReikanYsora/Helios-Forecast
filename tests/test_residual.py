"""Tests for the learned sky-residual correction.

sample_sky_residual is golden-tested against the card's sampleSkyResidual (same
constructed map, same queries). build_sky_residual_map is checked behaviourally:
ratio = production / model, the clamp, the too-little-history None, and that the
forecast assembly applies the ratio.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from custom_components.helios_forecast.forecast import build_forecast_series  # noqa: E402
from custom_components.helios_forecast.openmeteo import WeatherSeries  # noqa: E402
from custom_components.helios_forecast.solar.irradiance import PanelOrientation  # noqa: E402
from custom_components.helios_forecast.solar.power import (  # noqa: E402
    PvLayout,
    WeatherSample,
    compute_pv_power_per_array,
    compute_pv_power_weighted,
)
from custom_components.helios_forecast.solar.residual import (  # noqa: E402
    LEARN_SUBSAMPLES,
    M_MAX,
    ProductionBucket,
    SkyResidualInput,
    SkyResidualMap,
    ABOVE_PANELS_RATIO,
    capped_model_kwh,
    without_catch_ups,
    _dt,
    _nearest_cloud_idx,
    build_sky_residual_map,
    sample_sky_residual,
)

_LAT, _LON = 48.8566, 2.3522


# --- golden: sample_sky_residual ------------------------------------------------


def test_sample_matches_card() -> None:
    data = json.loads((_REPO_ROOT / "tests" / "fixtures" / "sky_sample.json").read_text())
    mp = data["map"]
    sky_map = SkyResidualMap(
        n_az=mp["nAz"],
        n_alt=mp["nAlt"],
        m=mp["m"],
        conf=mp["conf"],
        global_ratio=mp["globalRatio"],
        total_weight=0.0,
        visited_cells=0,
    )
    for q in data["queries"]:
        got = sample_sky_residual(sky_map, q["az"], q["alt"])
        assert abs(got - q["expected"]) < 1e-9, q


# --- helpers --------------------------------------------------------------------


def test_nearest_cloud_idx() -> None:
    times = [0.0, 10.0, 20.0, 30.0]
    assert _nearest_cloud_idx(times, 11.0) == 1
    assert _nearest_cloud_idx(times, 16.0) == 2
    assert _nearest_cloud_idx(times, -5.0) == 0
    assert _nearest_cloud_idx([], 5.0) == -1


# --- build scaffolding ----------------------------------------------------------


def _layout() -> PvLayout:
    return PvLayout(orientations=[PanelOrientation(30, 180)], shares=[1.0], coords=[None], total_kwp=5.0)


def _midday_buckets() -> list[ProductionBucket]:
    buckets = []
    for day in (21, 22):
        for hour in range(9, 16):
            start = datetime(2026, 6, day, hour, tzinfo=timezone.utc).timestamp() * 1000.0
            buckets.append(ProductionBucket(start_ms=start, end_ms=start + 3_600_000, kwh=0.0))
    return buckets


def _constant_weather(n: int) -> dict:
    return {
        "cloud": [10.0] * n,
        "shortwave": [600.0] * n,
        "direct": [450.0] * n,
        "diffuse": [120.0] * n,
        "temp": [20.0] * n,
        "wind": [2.0] * n,
    }


def _model_kwh(bucket: ProductionBucket, inp: SkyResidualInput) -> float:
    """Replicate the build's per-bucket model so we can set production to a known ratio."""
    k = inp.layout.total_kwp * 10.0
    mid = (bucket.start_ms + bucket.end_ms) / 2
    ci = _nearest_cloud_idx(inp.cloud_times, mid)
    sample = WeatherSample(
        cloud=inp.cloud[ci],
        ghi=inp.shortwave[ci],
        direct=inp.direct[ci],
        diffuse=inp.diffuse[ci],
        temp=inp.temp[ci],
        wind=inp.wind[ci],
    )
    w_sum, w_n = 0.0, 0
    for s in range(LEARN_SUBSAMPLES):
        sub_t = bucket.start_ms + (s + 0.5) * (bucket.end_ms - bucket.start_ms) / LEARN_SUBSAMPLES
        moment = _dt(sub_t)
        w_sum += compute_pv_power_weighted(moment, inp.lat, inp.lon, sample, inp.layout)
        w_n += 1
    return (w_sum / w_n) * k / 1000.0


def _input(buckets: list[ProductionBucket], **over) -> SkyResidualInput:
    times = [b.start_ms for b in buckets]
    w = _constant_weather(len(times))
    base = dict(
        lat=_LAT,
        lon=_LON,
        layout=_layout(),
        production=buckets,
        inverter_max_w=math.inf,
        cloud_times=times,
        cloud=w["cloud"],
        shortwave=w["shortwave"],
        direct=w["direct"],
        diffuse=w["diffuse"],
        temp=w["temp"],
        wind=w["wind"],
        now_ms=datetime(2026, 6, 23, tzinfo=timezone.utc).timestamp() * 1000.0,
    )
    base.update(over)
    return SkyResidualInput(**base)


# --- build behaviour ------------------------------------------------------------


def test_build_none_cases() -> None:
    assert build_sky_residual_map(_input([])) is None  # no production
    buckets = _midday_buckets()
    assert build_sky_residual_map(_input(buckets, layout=PvLayout([], [], [], 0.0))) is None  # no kWp


def test_ratio_one_when_production_matches_model() -> None:
    buckets = _midday_buckets()
    inp0 = _input(buckets)
    matched = [ProductionBucket(b.start_ms, b.end_ms, _model_kwh(b, inp0)) for b in buckets]
    sky_map = build_sky_residual_map(_input(matched))
    assert sky_map is not None
    assert abs(sky_map.global_ratio - 1.0) < 1e-9


def _low_sun_buckets() -> list[ProductionBucket]:
    """Early and late hours, where the model is small enough that several times it is still an hour
    the panels could physically have delivered. At midday the plausibility guard bites first."""
    buckets = []
    for day in range(12, 23):
        for hour in (5, 18):
            start = datetime(2026, 6, day, hour, tzinfo=timezone.utc).timestamp() * 1000.0
            buckets.append(ProductionBucket(start_ms=start, end_ms=start + 3_600_000, kwh=0.0))
    return buckets


def test_the_silence_before_a_catch_up_is_not_learned_as_darkness() -> None:
    """A cloud-read meter goes quiet all morning, then books it at once (#71)."""
    buckets = _midday_buckets()
    inp0 = _input(buckets)
    real = [_model_kwh(b, inp0) for b in buckets]
    metered = real.copy()
    metered[2:6] = [0.0, 0.0, 0.0, sum(real[2:6]) + 40.0]
    history = [ProductionBucket(b.start_ms, b.end_ms, kwh) for b, kwh in zip(buckets, metered)]

    kept = without_catch_ups(history, inp0.layout.total_kwp)

    assert [b.kwh for b in kept] == real[:2] + real[6:]
    spoiled, clean = build_sky_residual_map(_input(history)), build_sky_residual_map(_input(kept))
    assert spoiled is not None and clean is not None
    assert spoiled.global_ratio < 0.9
    assert abs(clean.global_ratio - 1.0) < 1e-9
    # Ordinary nights and an ordinary morning after them are untouched.
    quiet = [ProductionBucket(b.start_ms, b.end_ms, kwh) for b, kwh in zip(buckets, [0.0, 0.0, 1.0, 2.0])]
    assert without_catch_ups(quiet, 5.0) == quiet


def test_ratio_clamped_high() -> None:
    buckets = _low_sun_buckets()
    inp0 = _input(buckets)
    over = [ProductionBucket(b.start_ms, b.end_ms, 5.0 * _model_kwh(b, inp0)) for b in buckets]
    # Still a possible hour on this roof, so the ceiling is what limits it and not the guard.
    assert all(b.kwh < ABOVE_PANELS_RATIO * inp0.layout.total_kwp for b in over)
    sky_map = build_sky_residual_map(_input(over))
    assert sky_map is not None
    assert sky_map.global_ratio == M_MAX  # 5x clamps to the ceiling


_ENTRY_CAP_W = 2000.0  # 2 kW on the 5 kWp array, so the clip bites around noon


def _entry_capped_model_kwh(bucket: ProductionBucket, inp: SkyResidualInput, cap_w: float) -> float:
    """The build's per-bucket model with the entry-level inverter cap applied, subsample by subsample.

    Clipping the hourly mean is not the same thing: the sun moves inside the hour, so the cap binds on
    some subsamples and not on others.
    """
    k = inp.layout.total_kwp * 10.0
    mid = (bucket.start_ms + bucket.end_ms) / 2
    ci = _nearest_cloud_idx(inp.cloud_times, mid)
    sample = WeatherSample(
        cloud=inp.cloud[ci],
        ghi=inp.shortwave[ci],
        direct=inp.direct[ci],
        diffuse=inp.diffuse[ci],
        temp=inp.temp[ci],
        wind=inp.wind[ci],
    )
    total, n = 0.0, 0
    for s in range(LEARN_SUBSAMPLES):
        sub_t = bucket.start_ms + (s + 0.5) * (bucket.end_ms - bucket.start_ms) / LEARN_SUBSAMPLES
        moment = _dt(sub_t)
        pcts = compute_pv_power_per_array(moment, inp.lat, inp.lon, sample, inp.layout)
        total += min(cap_w, capped_model_kwh(pcts, inp.layout, k) * 1000.0) / 1000.0
        n += 1
    return total / n


def test_the_learning_applies_the_entry_level_inverter_cap() -> None:
    """A DC-oversized array clips at the inverter around noon. The forecast path applies that cap, so
    the learning has to as well, or it reads the clip as a sky the model got wrong and pays for it
    again on every cloudy hour that never clips."""
    buckets = _midday_buckets()
    inp0 = _input(buckets, inverter_max_w=_ENTRY_CAP_W)
    # Production is exactly the clipped model: the sky was right, only the inverter got in the way.
    clipped = [ProductionBucket(b.start_ms, b.end_ms, _entry_capped_model_kwh(b, inp0, _ENTRY_CAP_W)) for b in buckets]

    sky_map = build_sky_residual_map(_input(clipped, inverter_max_w=_ENTRY_CAP_W))

    assert sky_map is not None
    assert abs(sky_map.global_ratio - 1.0) < 1e-9


def test_one_impossible_hour_does_not_move_the_learning() -> None:
    """A meter that is replaced, or restored from an older backup, files one enormous hour. The map
    aggregates ratios as a weighted mean, so a single such hour drags the whole 60-day correction."""
    buckets = _midday_buckets()
    inp0 = _input(buckets)
    matched = [ProductionBucket(b.start_ms, b.end_ms, _model_kwh(b, inp0)) for b in buckets]
    clean = build_sky_residual_map(_input(matched))
    assert clean is not None and abs(clean.global_ratio - 1.0) < 1e-9

    # One hour at 900 kWh on a 5 kWp roof: about 180 times what the panels can physically deliver.
    spiked = list(matched)
    spiked[3] = ProductionBucket(matched[3].start_ms, matched[3].end_ms, 900.0)
    sky_map = build_sky_residual_map(_input(spiked))

    assert sky_map is not None
    assert abs(sky_map.global_ratio - 1.0) < 1e-9


def _capped_layout() -> PvLayout:
    # Same 5 kWp single-array layout as _layout(), plus a per-array inverter cap tight enough that
    # a clear midday hour saturates it (5 kWp at full pct -> up to 5000 W; the cap is 2000 W).
    return PvLayout(orientations=[PanelOrientation(30, 180)], shares=[1.0], coords=[None], total_kwp=5.0, caps=[2000.0])


def _theoretical_model_kwh(bucket: ProductionBucket, inp: SkyResidualInput) -> float:
    """Model kWh ignoring any per-array cap (what an uncapped panel would theoretically produce)."""
    k = inp.layout.total_kwp * 10.0
    mid = (bucket.start_ms + bucket.end_ms) / 2
    ci = _nearest_cloud_idx(inp.cloud_times, mid)
    sample = WeatherSample(
        cloud=inp.cloud[ci],
        ghi=inp.shortwave[ci],
        direct=inp.direct[ci],
        diffuse=inp.diffuse[ci],
        temp=inp.temp[ci],
        wind=inp.wind[ci],
    )
    w_sum, w_n = 0.0, 0
    for s in range(LEARN_SUBSAMPLES):
        sub_t = bucket.start_ms + (s + 0.5) * (bucket.end_ms - bucket.start_ms) / LEARN_SUBSAMPLES
        moment = _dt(sub_t)
        w_sum += compute_pv_power_weighted(moment, inp.lat, inp.lon, sample, inp.layout)
        w_n += 1
    return (w_sum / w_n) * k / 1000.0


def _capped_bucket_model_kwh(bucket: ProductionBucket, inp: SkyResidualInput) -> float:
    """Model kWh with the layout's per-array cap applied, the way build_sky_residual_map computes it."""
    k = inp.layout.total_kwp * 10.0
    mid = (bucket.start_ms + bucket.end_ms) / 2
    ci = _nearest_cloud_idx(inp.cloud_times, mid)
    sample = WeatherSample(
        cloud=inp.cloud[ci],
        ghi=inp.shortwave[ci],
        direct=inp.direct[ci],
        diffuse=inp.diffuse[ci],
        temp=inp.temp[ci],
        wind=inp.wind[ci],
    )
    w_sum_kwh, w_n = 0.0, 0
    for s in range(LEARN_SUBSAMPLES):
        sub_t = bucket.start_ms + (s + 0.5) * (bucket.end_ms - bucket.start_ms) / LEARN_SUBSAMPLES
        moment = _dt(sub_t)
        pcts = compute_pv_power_per_array(moment, inp.lat, inp.lon, sample, inp.layout)
        w_sum_kwh += capped_model_kwh(pcts, inp.layout, k)
        w_n += 1
    return w_sum_kwh / w_n


def test_build_applies_per_array_cap_to_the_model() -> None:
    # Production set to the CAPPED model kWh (what a real, cap-limited install actually harvests) must
    # learn ratio 1, not a ratio that conflates the hardware clip with weather bias. Before the fix the
    # build used the uncapped theoretical model, which is strictly higher whenever the cap bites, so the
    # learned ratio would come out under 1 even though production exactly matches the physically capped
    # model.
    buckets = _midday_buckets()
    inp0 = _input(buckets, layout=_capped_layout())
    theoretical = [_theoretical_model_kwh(b, inp0) for b in buckets]
    capped = [_capped_bucket_model_kwh(b, inp0) for b in buckets]
    assert any(c < t - 1e-9 for c, t in zip(capped, theoretical))  # the cap actually bites at some hour

    matched = [ProductionBucket(b.start_ms, b.end_ms, c) for b, c in zip(buckets, capped)]
    sky_map = build_sky_residual_map(_input(matched, layout=_capped_layout()))
    assert sky_map is not None
    assert abs(sky_map.global_ratio - 1.0) < 1e-9


def test_build_survives_missing_cloud_hours() -> None:
    # Open-Meteo can leave a cloud hour as None, which _clamp_pct used to
    # crash on it (math.isfinite(None) -> TypeError). The build must instead treat the gap as clear
    # (0 %) and still produce a map.
    buckets = _midday_buckets()
    inp0 = _input(buckets)
    matched = [ProductionBucket(b.start_ms, b.end_ms, _model_kwh(b, inp0)) for b in buckets]
    cloud_with_gaps = [None if i % 3 == 0 else 10.0 for i in range(len(matched))]
    sky_map = build_sky_residual_map(_input(matched, cloud=cloud_with_gaps))
    assert sky_map is not None


def test_forecast_applies_ratio() -> None:
    # A flat map returning 0.5 everywhere halves the corrected curve, raw untouched.
    n = 36 * 18
    half = SkyResidualMap(
        n_az=36, n_alt=18, m=[0.5] * n, conf=[1.0] * n, global_ratio=0.5, total_weight=99, visited_cells=n
    )
    base = datetime(2026, 6, 21, tzinfo=timezone.utc)
    weather = WeatherSeries(
        times=[base + timedelta(hours=h) for h in range(25)],
        cloud=[20.0] * 25,
        shortwave=[500.0] * 25,
        direct=[350.0] * 25,
        diffuse=[120.0] * 25,
        temp=[18.0] * 25,
        wind=[3.0] * 25,
        snow=[0.0] * 25,
    )
    start = datetime(2026, 6, 21, tzinfo=timezone.utc)
    end = datetime(2026, 6, 21, 23, 59, tzinfo=timezone.utc)
    pts = build_forecast_series(
        weather, _layout(), _LAT, _LON, start=start, end=end, step_minutes=60, residual_map=half
    )
    for p in pts:
        assert abs(p.pv_w - 0.5 * p.pv_raw_w) < 1e-9


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("all residual tests passed")


# --- curtailed hours are censored, not learned as low ---------------------------


def test_curtailed_hours_below_the_model_are_left_out_of_the_learning() -> None:
    """A flagged hour whose measurement sits under the model carries no sky information: without the
    censor, a run of full-battery afternoons dragged the learned ratio well below 1."""
    buckets = _midday_buckets()
    inp0 = _input(buckets)
    matched = [ProductionBucket(b.start_ms, b.end_ms, _model_kwh(b, inp0)) for b in buckets]
    # Half the hours clipped to a fifth of the model and flagged as curtailed.
    clipped = [
        ProductionBucket(b.start_ms, b.end_ms, 0.2 * _model_kwh(b, inp0), curtailed=(i % 2 == 0))
        for i, b in enumerate(buckets)
    ]
    mixed = [c if c.curtailed else m for c, m in zip(clipped, matched)]
    sky = build_sky_residual_map(_input(mixed))
    assert sky is not None
    assert abs(sky.global_ratio - 1.0) < 0.05
    # The same clipped hours unflagged pull the ratio down: the censor is what kept it at 1.
    unflagged = [ProductionBucket(b.start_ms, b.end_ms, b.kwh) for b in mixed]
    sky_raw = build_sky_residual_map(_input(unflagged))
    assert sky_raw is not None
    assert sky_raw.global_ratio < 0.7


def test_curtailed_hours_at_or_above_the_model_still_count() -> None:
    """The bound is not binding when the measurement reaches the model: the sample is kept as is."""
    buckets = _midday_buckets()
    inp0 = _input(buckets)
    over = [ProductionBucket(b.start_ms, b.end_ms, 1.5 * _model_kwh(b, inp0), curtailed=True) for b in buckets]
    sky = build_sky_residual_map(_input(over))
    assert sky is not None
    assert abs(sky.global_ratio - 1.5) < 0.05
