"""Density ratio, z-score, Detector scoring, and the Detect API."""

import statistics
from datetime import date, timedelta

import pytest

from gnssiw.detection import (
    BAND_EDGES,
    EARTH_RADIUS_KM,
    MIN_HISTORY_DAYS,
    band_area_fraction,
    band_density_weights,
    band_index,
    baseline_rate,
    daily_scale,
    density_ratio,
    drop_streak,
    expected_profiles,
    is_flagged,
    quiet_history,
    rolling_zscore,
)
from gnssiw.keys import daily_counts_pk
from gnssiw.models import BoundingBox, Region
from gnssiw.regions import SEED_REGIONS, region_by_id
from gnssiw.store import from_dynamo, region_to_item, to_dynamo
from tests.api_helpers import api_event, response_body
from tests.fakes import FakeTable, RecordingPlanner, detect_store

HISTORY = [1.0, 1.05, 0.98, 1.1, 0.95, 1.02, 0.97, 1.08, 1.0, 0.99, 1.04, 0.96, 1.01, 1.03]

# Day-to-day wobble used to build a believable window. A flat window has zero
# variance, which makes the z-score undefined rather than large.
JITTER = (1.0, 1.04, 0.97, 1.02, 0.99, 1.05, 0.96)
WINDOW_DAY = "2026-10-04"


def _window_counts(
    *,
    day: str = WINDOW_DAY,
    days: int = 21,
    provider: str = "planetiq",
    baltic_factor: float = 1.0,
    baltic_days: int = 1,
) -> list[dict[str, object]]:
    """DailyCounts rows for every seed region the provider can see.

    Counts are drawn from the latitude-band baseline itself, so a normal day
    scores near 1.0. Each region gets its own phase of ``JITTER`` — if they
    all moved together the control fit would cancel the wobble exactly and
    leave no variance to measure against.
    """
    end = date.fromisoformat(day)
    dates = [(end - timedelta(days=offset)).isoformat() for offset in reversed(range(days))]
    low_days = set(dates[-baltic_days:])
    rows: list[dict[str, object]] = []
    for phase, region in enumerate(SEED_REGIONS):
        nominal = expected_profiles(
            provider,
            region.area_km2,
            center_lat=region.bbox.center_lat,
        )
        if nominal <= 0:
            continue
        for index, stored_day in enumerate(dates):
            factor = JITTER[(index + phase) % len(JITTER)]
            if region.region_id == "baltic" and stored_day in low_days:
                factor *= baltic_factor
            rows.append(
                {
                    "pk": daily_counts_pk(region.region_id, provider),
                    "date": stored_day,
                    "count": round(nominal * factor),
                    "expected": nominal,
                }
            )
    return rows


def test_density_ratio_matches_the_october_baltic_inputs():
    assert density_ratio(35, 251) == pytest.approx(35 / 251)
    with pytest.raises(ValueError):
        density_ratio(-1, 10)
    with pytest.raises(ValueError):
        density_ratio(1, 0)
    with pytest.raises(ValueError):
        density_ratio(True, 10)


def test_expected_profiles_scale_with_area():
    assert expected_profiles("spire", 20_000, rate_per_10k_km2=0.2) == pytest.approx(0.4)
    small = expected_profiles("planetiq", 10_000, rate_per_10k_km2=0.15)
    large = expected_profiles("planetiq", 30_000, rate_per_10k_km2=0.15)
    assert large == pytest.approx(small * 3)


def test_rolling_zscore_uses_the_sample_standard_deviation():
    today = 0.14
    expected = (today - statistics.mean(HISTORY)) / statistics.stdev(HISTORY)
    assert rolling_zscore(today, HISTORY) == pytest.approx(expected)
    assert rolling_zscore(today, HISTORY[: MIN_HISTORY_DAYS - 1]) is None
    flat = [1.0] * MIN_HISTORY_DAYS
    assert rolling_zscore(1.0, flat) == 0.0
    assert rolling_zscore(0.2, flat) is None


def test_flag_requires_a_low_ratio_and_an_unusual_drop():
    assert is_flagged(0.49, -2.0) is True
    assert is_flagged(0.5, -3.0) is False
    assert is_flagged(0.1, -1.9) is False
    assert is_flagged(0.1, None) is False


def test_detector_flags_the_baltic_drop_and_not_the_control(detector):
    result = detector.run(
        {
            "date": "2026-10-04",
            "series": {
                "baltic#planetiq": {"count": 35, "expected": 251, "history": HISTORY},
                "north-atlantic#planetiq": {"count": 105, "expected": 100, "history": HISTORY},
            },
        }
    )
    by_region = {row["regionId"]: row for row in result["anomalies"]}
    assert by_region["baltic"]["flagged"] is True
    assert by_region["baltic"]["ratio"] == pytest.approx(35 / 251)
    assert by_region["baltic"]["z"] < -2
    assert by_region["north-atlantic"]["flagged"] is False
    assert result["flagged"] == 1


def test_short_history_is_scored_but_not_flagged(detector):
    result = detector.run(
        {
            "date": "2026-10-04",
            "series": {"baltic#spire": {"count": 1, "expected": 100, "history": [1.0, 1.0]}},
        }
    )
    row = result["anomalies"][0]
    assert row["z"] is None
    assert row["flagged"] is False


def test_window_env_is_honored(detector, monkeypatch):
    monkeypatch.setenv("Z_WINDOW_DAYS", "14")
    assert detector.run({"date": "2026-10-04"})["windowDays"] == 14
    monkeypatch.setenv("Z_WINDOW_DAYS", "3")
    with pytest.raises(ValueError):
        detector.run({"date": "2026-10-04"})


def test_list_regions(request_handler):
    result = request_handler.route(api_event("GET", "/regions"))
    assert result["statusCode"] == 200
    body = response_body(result)
    assert [region["id"] for region in body["regions"]] == [
        "baltic",
        "black-sea",
        "north-atlantic",
        "north-pacific",
    ]


def test_timeseries_status_codes(request_handler):
    missing = request_handler.route(
        api_event("GET", "/regions/{id}/timeseries", path_params={"id": "nope"}, query={})
    )
    assert missing["statusCode"] == 404

    bad_query = request_handler.route(
        api_event("GET", "/regions/{id}/timeseries", path_params={"id": "baltic"})
    )
    assert bad_query["statusCode"] == 400

    bad_provider = request_handler.route(
        api_event(
            "GET",
            "/regions/{id}/timeseries",
            path_params={"id": "baltic"},
            query={"provider": "gps", "from": "2026-10-01", "to": "2026-10-31"},
        )
    )
    assert bad_provider["statusCode"] == 400

    backwards = request_handler.route(
        api_event(
            "GET",
            "/regions/{id}/timeseries",
            path_params={"id": "baltic"},
            query={"provider": "spire", "from": "2026-10-31", "to": "2026-10-01"},
        )
    )
    assert backwards["statusCode"] == 400

    ok = request_handler.route(
        api_event(
            "GET",
            "/regions/{id}/timeseries",
            path_params={"id": "baltic"},
            query={"provider": "spire", "from": "2026-10-01", "to": "2026-10-31"},
        )
    )
    assert ok["statusCode"] == 200
    assert response_body(ok)["points"] == []


def test_create_region_validates_the_box(request_handler):
    created = request_handler.route(
        api_event(
            "POST",
            "/regions",
            body={
                "name": "Gulf of Bothnia",
                "minLat": 60,
                "maxLat": 66,
                "minLon": 16,
                "maxLon": 26,
            },
        )
    )
    assert created["statusCode"] == 201
    assert response_body(created)["id"] == "custom-gulf-of-bothnia"
    assert response_body(created)["type"] == "custom"

    inverted = request_handler.route(
        api_event(
            "POST",
            "/regions",
            body={"name": "Nope", "minLat": 10, "maxLat": 0, "minLon": 0, "maxLon": 1},
        )
    )
    assert inverted["statusCode"] == 400

    duplicate = Region(
        region_id="custom-gulf-of-bothnia",
        name="Gulf of Bothnia",
        bbox=BoundingBox(60, 66, 16, 26),
        type="custom",
        area_km2=1,
    )
    from gnssiw.regions import SEED_REGIONS

    again = request_handler.route(
        api_event(
            "POST",
            "/regions",
            body={
                "name": "Gulf of Bothnia",
                "minLat": 60,
                "maxLat": 66,
                "minLon": 16,
                "maxLon": 26,
            },
        ),
        regions=[*SEED_REGIONS, duplicate],
    )
    assert again["statusCode"] == 400


def test_analyses_accepts_october_and_rejects_a_conflict(request_handler):
    accepted = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-01", "to": "2026-10-31"})
    )
    assert accepted["statusCode"] == 202
    job = response_body(accepted)
    assert job["status"] == "queued"
    assert job["jobId"].startswith("job-")
    assert job["filesDone"] == 0

    backwards = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-31", "to": "2026-10-01"})
    )
    assert backwards["statusCode"] == 400

    # 1 Jan through 1 May 2026 is 121 days.
    too_long = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-01-01", "to": "2026-05-01"})
    )
    assert too_long["statusCode"] == 400

    running = {
        "jobId": "job-running",
        "status": "running",
        "from": "2026-10-01",
        "to": "2026-10-10",
    }
    conflict = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-10", "to": "2026-10-12"}),
        jobs=[running],
    )
    assert conflict["statusCode"] == 409
    assert response_body(conflict)["jobId"] == "job-running"

    finished = {**running, "status": "done"}
    after = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-01", "to": "2026-10-10"}),
        jobs=[finished],
    )
    assert after["statusCode"] == 202

    missing = request_handler.route(
        api_event("GET", "/analyses/{id}", path_params={"id": "job-missing"})
    )
    assert missing["statusCode"] == 404
    found = request_handler.route(
        api_event("GET", "/analyses/{id}", path_params={"id": "job-running"}),
        jobs=[running],
    )
    assert found["statusCode"] == 200
    assert response_body(found)["status"] == "running"


def test_unknown_route_is_404(request_handler):
    result = request_handler.route(api_event("GET", "/hotspots"))
    assert result["statusCode"] == 404


def test_handler_turns_unexpected_errors_into_500(request_handler, monkeypatch):
    def explode(event, **kwargs):
        del event, kwargs
        raise RuntimeError("boom")

    monkeypatch.setattr(request_handler, "route", explode)
    result = request_handler.handler({}, None)
    assert result["statusCode"] == 500
    assert "boom" not in result["body"]


def test_sample_events_drive_the_detector(detector):
    import json
    from pathlib import Path

    event = json.loads(
        (Path(__file__).resolve().parents[1] / "events" / "detector.json").read_text(
            encoding="utf-8"
        )
    )
    result = detector.run(event)
    assert result["date"] == "2026-10-04"
    assert result["flagged"] == 1
    # The Baltic drop is two days old in the sample, which is what the
    # Cross-checker's two-day rule needs to reach High.
    assert result["streakDays"]["baltic#planetiq"] == 2


def test_the_detector_output_drives_the_cross_checker(detector, cross_checker):
    """Step Functions hands this object straight to the second state."""
    import json
    from pathlib import Path

    event = json.loads(
        (Path(__file__).resolve().parents[1] / "events" / "detector.json").read_text(
            encoding="utf-8"
        )
    )
    detected = detector.run(event)
    fused = cross_checker.run({**detected, "gpsjamOverlap": {"baltic": 0.42}})
    assert [(row["regionId"], row["risk"]) for row in fused["results"]] == [("baltic", "High")]
    # The streak came from the Detector's map, not the Cross-checker's default.
    assert fused["results"][0]["streakDays"] == 2
    assert [note["regionId"] for note in fused["notifications"]] == ["baltic"]


def test_yesterday_helper_used_when_the_schedule_omits_a_date(detector, monkeypatch):
    monkeypatch.setattr(detector, "yesterday_utc", lambda: date(2026, 11, 10))
    assert detector.run({"source": "schedule"})["date"] == "2026-11-10"


# --- latitude-band baseline ---------------------------------------------


def test_earth_radius_matches_the_region_helper():
    from gnssiw import regions as regions_module

    assert EARTH_RADIUS_KM == regions_module.EARTH_RADIUS_KM


def test_band_edges_cover_the_hemisphere_once():
    assert BAND_EDGES[0] == 0.0
    assert BAND_EDGES[-1] == 90.0
    assert sum(band_area_fraction(index) for index in range(len(BAND_EDGES) - 1)) == pytest.approx(
        1.0
    )
    assert band_index(0.0) == 0
    assert band_index(-59.5) == band_index(59.5) == 3
    assert band_index(90.0) == len(BAND_EDGES) - 2


def test_band_weights_are_area_normalised():
    for provider in ("planetiq", "spire", "cosmic2"):
        weights = band_density_weights(provider)
        weighted_mean = sum(
            weight * band_area_fraction(index) for index, weight in enumerate(weights)
        )
        assert weighted_mean == pytest.approx(1.0)
    with pytest.raises(ValueError):
        band_density_weights("gps")


def test_the_baseline_rises_with_latitude_for_the_polar_constellations():
    tropical = baseline_rate("planetiq", 5.0)
    baltic = baseline_rate("planetiq", region_by_id("baltic").bbox.center_lat)
    assert baltic > tropical > 0


def test_cosmic2_cannot_see_the_baltic():
    baltic = region_by_id("baltic")
    assert baseline_rate("cosmic2", baltic.bbox.center_lat) == 0.0
    assert expected_profiles("cosmic2", baltic.area_km2, center_lat=baltic.bbox.center_lat) == 0.0
    # The Black Sea sits inside the 24°-inclination coverage.
    black_sea = region_by_id("black-sea")
    assert (
        expected_profiles("cosmic2", black_sea.area_km2, center_lat=black_sea.bbox.center_lat) > 0
    )


def test_daily_scale_fits_the_control_regions():
    assert daily_scale([(100.0, 98.0), (200.0, 196.0)]) == pytest.approx(0.98)
    assert daily_scale([]) is None
    # A provider that delivered nothing anywhere cannot calibrate the day.
    assert daily_scale([(100.0, 0.0)]) is None


def test_drop_streak_counts_consecutive_low_days():
    assert drop_streak([1.0, 0.9, 0.4, 0.3]) == 2
    assert drop_streak([0.2, 0.9]) == 0
    assert drop_streak([]) == 0


def test_quiet_history_drops_the_days_that_were_themselves_anomalies():
    assert quiet_history([1.0, 0.98, 0.12, 0.13]) == [1.0, 0.98]
    assert quiet_history([0.2, 0.3]) == []


def test_a_long_event_keeps_its_z_score_while_normal_days_stay_in_the_window(detector):
    """The region's own low days must not become its baseline."""
    long_event = detector.run(
        {"date": WINDOW_DAY},
        store=detect_store(counts=_window_counts(baltic_factor=0.12, baltic_days=12, days=28)),
        regions=SEED_REGIONS,
    )
    baltic = next(row for row in long_event["anomalies"] if row["regionId"] == "baltic")
    assert baltic["streakDays"] == 12
    assert baltic["baselineDays"] == 16  # 27 prior days, 11 of them inside the event
    assert baltic["z"] < -2
    assert baltic["flagged"] is True

    # Past that, no normal day is left to compare with: z is null, which does
    # not flag. The ratio and the streak still carry the drop.
    exhausted = detector.run(
        {"date": WINDOW_DAY},
        store=detect_store(counts=_window_counts(baltic_factor=0.12, baltic_days=26, days=28)),
        regions=SEED_REGIONS,
    )
    baltic = next(row for row in exhausted["anomalies"] if row["regionId"] == "baltic")
    assert baltic["baselineDays"] < MIN_HISTORY_DAYS
    assert baltic["z"] is None
    assert baltic["flagged"] is False
    assert baltic["ratio"] < 0.2


# --- Detector over a stored window --------------------------------------


def test_detector_flags_a_window_drop_and_leaves_the_controls_alone(detector):
    store = detect_store(counts=_window_counts(baltic_factor=0.13, baltic_days=3))
    result = detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)

    by_region = {row["regionId"]: row for row in result["anomalies"]}
    assert set(by_region) == {"baltic", "black-sea", "north-atlantic", "north-pacific"}
    baltic = by_region["baltic"]
    assert baltic["flagged"] is True
    assert baltic["ratio"] == pytest.approx(0.13, abs=0.03)
    assert baltic["z"] < -2
    assert baltic["streakDays"] == 3
    for region_id in ("black-sea", "north-atlantic", "north-pacific"):
        assert by_region[region_id]["flagged"] is False
        assert by_region[region_id]["ratio"] == pytest.approx(1.0, abs=0.1)
    assert result["flagged"] == 1
    assert result["streakDays"]["baltic#planetiq"] == 3
    # The controls fit the day's scale, so it lands near the nominal level.
    assert result["scales"]["planetiq"] == pytest.approx(1.0, abs=0.1)


def test_detector_reports_latitudes_a_provider_cannot_reach(detector):
    store = detect_store(counts=_window_counts(provider="cosmic2"))
    result = detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)
    skipped = {(row["regionId"], row["provider"]) for row in result["skipped"]}
    assert ("baltic", "cosmic2") in skipped
    assert ("black-sea", "cosmic2") not in skipped
    assert all(row["regionId"] != "baltic" for row in result["anomalies"])


def test_detector_writes_ratios_and_flagged_rows(detector):
    store = detect_store(counts=_window_counts(baltic_factor=0.12, baltic_days=2))
    detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)

    scored = store.query_counts("baltic#planetiq", "2026-09-01", WINDOW_DAY)
    today = next(row for row in scored if row["date"] == WINDOW_DAY)
    assert today["ratio"] == pytest.approx(0.12, abs=0.03)
    assert today["z"] < -2
    assert today["count"] > 0  # Collect's attribute survived the update
    # Only the scored day is touched.
    assert all(row.get("ratio") is None for row in scored if row["date"] != WINDOW_DAY)

    stored = store.query_anomalies(WINDOW_DAY)
    assert [row["sk"] for row in stored] == ["baltic#planetiq"]
    assert stored[0]["flagged"] is True
    assert stored[0]["streakDays"] == 2
    assert stored[0]["regionId"] == "baltic"


def test_rescoring_a_day_keeps_the_cross_checkers_fields(detector):
    """A second Detector run must not re-arm an alert that already went out."""
    store = detect_store(counts=_window_counts(baltic_factor=0.12, baltic_days=2))
    detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)
    store.upsert_anomaly(
        {
            "date": WINDOW_DAY,
            "sk": "baltic#planetiq",
            "risk": "High",
            "gpsjamOverlap": 0.42,
            "alerted": True,
        }
    )
    detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)
    row = store.query_anomalies(WINDOW_DAY)[0]
    assert row["alerted"] is True
    assert row["risk"] == "High"
    assert row["gpsjamOverlap"] == pytest.approx(0.42)


def test_detector_reads_its_regions_from_the_table(detector):
    store = detect_store(
        regions=[region_to_item(region) for region in SEED_REGIONS],
        counts=_window_counts(baltic_factor=0.1, baltic_days=1),
    )
    result = detector.run({"date": WINDOW_DAY}, store=store)
    assert result["evaluated"] == 4
    assert result["flagged"] == 1


def test_a_missing_day_is_left_out_of_the_window(detector):
    rows = [row for row in _window_counts(baltic_factor=0.12) if row["date"] != "2026-10-01"]
    store = detect_store(counts=rows)
    result = detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)
    assert result["flagged"] == 1  # a gap is not a zero-profile day


def test_stub_mode_scores_nothing_without_a_series(detector):
    result = detector.run({"date": WINDOW_DAY})
    assert result["mode"] == "stub"
    assert result["anomalies"] == []


# --- store helpers -------------------------------------------------------


def test_numbers_round_trip_through_decimal():
    stored = to_dynamo({"ratio": 0.1, "nested": [{"z": -4.25}], "flagged": True, "count": 35})
    assert from_dynamo(stored) == {
        "ratio": 0.1,
        "nested": [{"z": -4.25}],
        "flagged": True,
        "count": 35,
    }
    assert from_dynamo(to_dynamo(None)) is None


def test_region_rows_keep_the_seed_order_with_custom_regions_last():
    store = detect_store(
        regions=[
            region_to_item(
                Region(
                    region_id="custom-gulf",
                    name="Gulf",
                    bbox=BoundingBox(60, 66, 16, 26),
                    type="custom",
                    area_km2=1.0,
                )
            ),
            *[region_to_item(region) for region in SEED_REGIONS],
        ]
    )
    assert [region.region_id for region in store.list_regions()] == [
        "baltic",
        "black-sea",
        "north-atlantic",
        "north-pacific",
        "custom-gulf",
    ]


def test_a_missing_table_is_a_clear_error():
    from gnssiw.store import DetectStore

    assert DetectStore.from_env({}) is None
    with pytest.raises(RuntimeError, match="REGIONS_TABLE"):
        DetectStore().list_regions()


# --- API against the tables ---------------------------------------------


def test_regions_come_from_the_table_and_fall_back_to_the_seeds(request_handler):
    custom = Region(
        region_id="custom-gulf-of-bothnia",
        name="Gulf of Bothnia",
        bbox=BoundingBox(60, 66, 16, 26),
        type="custom",
        area_km2=1.0,
    )
    store = detect_store(regions=[region_to_item(region) for region in (*SEED_REGIONS, custom)])
    listed = request_handler.route(api_event("GET", "/regions"), store=store)
    assert [region["id"] for region in response_body(listed)["regions"]][-1] == (
        "custom-gulf-of-bothnia"
    )

    empty = request_handler.route(api_event("GET", "/regions"), store=detect_store())
    assert len(response_body(empty)["regions"]) == len(SEED_REGIONS)


def test_creating_a_region_puts_a_row(request_handler):
    store = detect_store()
    created = request_handler.route(
        api_event(
            "POST",
            "/regions",
            body={
                "name": "Gulf of Bothnia",
                "minLat": 60,
                "maxLat": 66,
                "minLon": 16,
                "maxLon": 26,
            },
        ),
        store=store,
    )
    assert created["statusCode"] == 201
    assert [row["regionId"] for row in store.regions.rows()] == ["custom-gulf-of-bothnia"]
    assert store.get_region("custom-gulf-of-bothnia").type == "custom"


def test_timeseries_points_come_from_daily_counts(request_handler, detector):
    store = detect_store(counts=_window_counts(baltic_factor=0.12))
    detector.run({"date": WINDOW_DAY}, store=store, regions=SEED_REGIONS)
    result = request_handler.route(
        api_event(
            "GET",
            "/regions/{id}/timeseries",
            path_params={"id": "baltic"},
            query={"provider": "planetiq", "from": "2026-10-01", "to": WINDOW_DAY},
        ),
        store=store,
    )
    assert result["statusCode"] == 200
    points = response_body(result)["points"]
    assert [point["date"] for point in points] == [
        "2026-10-01",
        "2026-10-02",
        "2026-10-03",
        "2026-10-04",
    ]
    assert points[-1]["ratio"] == pytest.approx(0.12, abs=0.03)
    assert points[-1]["z"] < -2
    # Days the Detector has not scored report the count and a null ratio.
    assert points[0]["ratio"] is None
    assert points[0]["count"] > 0


def test_analyses_stores_a_job_and_invokes_the_planner_once_per_day(request_handler):
    store = detect_store()
    planner = RecordingPlanner()
    accepted = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-01", "to": "2026-10-31"}),
        store=store,
        planner=planner,
    )
    assert accepted["statusCode"] == 202
    job_id = response_body(accepted)["jobId"]

    assert len(planner.payloads) == 31
    assert planner.payloads[0] == {
        "date": "2026-10-01",
        "providers": ["planetiq", "spire", "cosmic2"],
        "jobId": job_id,
        "source": "analyses",
    }
    assert planner.payloads[-1]["date"] == "2026-10-31"

    stored = store.get_job(job_id)
    assert stored["status"] == "queued"
    assert stored["days"] == 31
    assert stored["created"].startswith("20")

    # A second overlapping range sees the stored job, not an in-request list.
    conflict = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-15", "to": "2026-10-20"}),
        store=store,
        planner=planner,
    )
    assert conflict["statusCode"] == 409
    assert response_body(conflict)["jobId"] == job_id
    assert len(planner.payloads) == 31  # nothing extra was enqueued


def test_analysis_progress_is_read_from_the_table(request_handler):
    store = detect_store(
        jobs=[
            {
                "jobId": "job-october",
                "status": "running",
                "from": "2026-10-01",
                "to": "2026-10-31",
                "filesDone": 120,
                "filesTotal": 372,
            }
        ]
    )
    found = request_handler.route(
        api_event("GET", "/analyses/{id}", path_params={"id": "job-october"}),
        store=store,
    )
    assert found["statusCode"] == 200
    assert response_body(found) == {
        "jobId": "job-october",
        "status": "running",
        "from": "2026-10-01",
        "to": "2026-10-31",
        "filesDone": 120,
        "filesTotal": 372,
    }
    missing = request_handler.route(
        api_event("GET", "/analyses/{id}", path_params={"id": "job-nope"}),
        store=store,
    )
    assert missing["statusCode"] == 404


def test_a_failed_planner_fan_out_marks_the_job_failed(request_handler):
    store = detect_store()
    broken = RecordingPlanner(fail=True)
    result = request_handler.route(
        api_event("POST", "/analyses", body={"from": "2026-10-01", "to": "2026-10-02"}),
        store=store,
        planner=broken,
    )
    assert result["statusCode"] == 502
    job_id = response_body(result)["jobId"]
    assert store.get_job(job_id)["status"] == "failed"


def test_invoke_planner_needs_its_function_name(request_handler, monkeypatch):
    monkeypatch.delenv("PLANNER_FUNCTION", raising=False)
    with pytest.raises(RuntimeError, match="PLANNER_FUNCTION"):
        request_handler.invoke_planner([{"date": "2026-10-01"}])


def test_the_api_only_reaches_for_tables_outside_stub_mode(request_handler, monkeypatch):
    assert request_handler.default_store() is None
    monkeypatch.setenv("GNSSIW_STUB", "0")
    monkeypatch.delenv("REGIONS_TABLE", raising=False)
    monkeypatch.delenv("DAILY_COUNTS_TABLE", raising=False)
    monkeypatch.delenv("ANOMALIES_TABLE", raising=False)
    monkeypatch.delenv("JOBS_TABLE", raising=False)
    assert request_handler.default_store() is None


def test_the_fake_table_rejects_an_expression_it_cannot_parse():
    table = FakeTable("pk")
    with pytest.raises(AssertionError):
        table.update_item(Key={"pk": "a"}, UpdateExpression="REMOVE ratio")
