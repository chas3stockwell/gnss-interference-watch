"""GPSJam classification, risk scores, and the alert API."""

import gzip
import importlib.util
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import h3
import pytest

from gnssiw.gpsjam import (
    GpsjamCache,
    cell_centroid,
    daily_csv_url,
    decode_http_body,
    gpsjam_level,
    overlap_by_region,
    overlap_fraction,
    paired_correlation,
    parse_gpsjam_csv,
)
from gnssiw.keys import anomaly_sk, gpsjam_cache_key
from gnssiw.regions import SEED_REGIONS, region_by_id
from gnssiw.risk import assign_risk, pearson, should_notify
from tests.api_helpers import api_event, response_body
from tests.fakes import FakeBedrock, FakeSns, FakeTextStore, detect_store

ROOT = Path(__file__).resolve().parents[1]
HISTORY = [1.0, 1.05, 0.98, 1.1, 0.95, 1.02, 0.97, 1.08, 1.0, 0.99, 1.04, 0.96, 1.01, 1.03]


def test_gpsjam_levels_follow_the_published_cutoffs():
    assert gpsjam_level(0, 10) == "high"
    assert gpsjam_level(80, 20) == "high"
    # (11 - 1) / 100 = 0.10, and high starts strictly above 10%.
    assert gpsjam_level(89, 11) == "medium"
    assert gpsjam_level(98, 2) == "low"
    assert gpsjam_level(0, 0) == "low"
    assert overlap_fraction(["high", "low", "high", "medium"]) == pytest.approx(0.5)
    assert overlap_fraction([]) == 0.0


def test_parse_gpsjam_csv_and_url():
    rows = parse_gpsjam_csv("hex,count_good_aircraft,count_bad_aircraft\nabc,0,10\ndef,98,2\n")
    assert [row["level"] for row in rows] == ["high", "low"]
    assert daily_csv_url(date(2026, 10, 4)).endswith("/2026-10-04-h3_4.csv")
    with pytest.raises(ValueError):
        parse_gpsjam_csv("lat,lon\n1,2\n")


def test_pearson_correlation():
    assert pearson([1, 2, 3], [1, 2, 3]) == pytest.approx(1.0)
    assert pearson([1, 2, 3], [3, 2, 1]) == pytest.approx(-1.0)
    assert pearson([1, 2], [1, 2]) is None
    assert pearson([1, 1, 1], [1, 2, 3]) is None


def test_high_risk_needs_gpsjam_agreement_and_a_streak():
    assert assign_risk(ratio=0.14, z_score=-3.0, gpsjam_overlap=0.4, streak_days=2) == "High"
    assert assign_risk(ratio=0.14, z_score=-3.0, gpsjam_overlap=0.4, streak_days=1) == "Medium"
    # A provider outage: the profiles vanished, but airplanes did not agree.
    assert assign_risk(ratio=0.14, z_score=-3.0, gpsjam_overlap=0.0, streak_days=10) == "Medium"
    assert assign_risk(ratio=1.05, z_score=0.2, gpsjam_overlap=0.0, streak_days=0) == "Low"
    assert assign_risk(ratio=0.6, z_score=-1.6, gpsjam_overlap=0.2, streak_days=1) == "Medium"
    with pytest.raises(ValueError):
        assign_risk(ratio=0.1, z_score=-3.0, gpsjam_overlap=1.2, streak_days=2)


def test_should_notify_suppresses_a_repeat_and_respects_the_bar():
    assert should_notify(risk="High", min_risk="High", already_alerted=False) is True
    assert should_notify(risk="High", min_risk="High", already_alerted=True) is False
    assert should_notify(risk="Medium", min_risk="High", already_alerted=False) is False
    assert should_notify(risk="High", min_risk="Medium", already_alerted=False) is True


def _detected(detector):
    return detector.run(
        {
            "date": "2026-10-04",
            "series": {
                "baltic#planetiq": {"count": 35, "expected": 251, "history": HISTORY},
                "north-atlantic#planetiq": {"count": 105, "expected": 100, "history": HISTORY},
            },
        }
    )


def test_cross_checker_alerts_once_for_an_ongoing_high_event(detector, cross_checker):
    detected = _detected(detector)
    detected["gpsjamOverlap"] = {"baltic": 0.42}
    detected["streakDays"] = {"baltic#planetiq": 5}
    fused = cross_checker.run(detected)
    assert [row["regionId"] for row in fused["results"]] == ["baltic"]
    assert fused["results"][0]["risk"] == "High"
    assert fused["results"][0]["alerted"] is True
    assert "Baltic Sea" in fused["results"][0]["summary"]
    assert len(fused["notifications"]) == 1

    again = cross_checker.run({**detected, "anomalies": fused["results"]})
    assert again["notifications"] == []
    assert again["results"][0]["alerted"] is True


def test_cross_checker_does_not_email_a_drop_gpsjam_did_not_confirm(detector, cross_checker):
    detected = _detected(detector)
    detected["gpsjamOverlap"] = {"baltic": 0.0}
    fused = cross_checker.run(detected)
    assert fused["results"][0]["risk"] == "Medium"
    assert fused["notifications"] == []


def test_sample_cross_checker_event(cross_checker):
    event = json.loads((ROOT / "events" / "cross-checker.json").read_text(encoding="utf-8"))
    result = cross_checker.run(event)
    assert result["notifications"][0]["risk"] == "High"


def test_hotspots_and_subscriptions(alert_api, monkeypatch):
    monkeypatch.setattr(alert_api, "yesterday_utc", lambda: date(2026, 11, 10))
    latest = alert_api.route(api_event("GET", "/hotspots"))
    assert latest["statusCode"] == 200
    assert response_body(latest)["date"] == "2026-11-10"
    assert response_body(latest)["hotspots"] == []

    bad_date = alert_api.route(api_event("GET", "/hotspots", query={"date": "10/04/2026"}))
    assert bad_date["statusCode"] == 400

    supplied = alert_api.route(
        api_event("GET", "/hotspots", query={"date": "2026-10-04"}),
        hotspots=[{"regionId": "baltic", "risk": "High"}],
    )
    assert response_body(supplied)["hotspots"][0]["regionId"] == "baltic"

    created = alert_api.route(
        api_event(
            "POST", "/subscriptions", body={"email": "pilot@example.com", "regionIds": ["baltic"]}
        )
    )
    assert created["statusCode"] == 201
    body = response_body(created)
    assert body["confirmed"] is False
    assert body["minRisk"] == "High"
    assert body["regionIds"] == ["baltic"]
    assert body["subscriptionId"].startswith("sub-")

    assert (
        alert_api.route(api_event("POST", "/subscriptions", body={"email": "nope"})).get(
            "statusCode"
        )
        == 400
    )
    assert (
        alert_api.route(
            api_event(
                "POST",
                "/subscriptions",
                body={"email": "pilot@example.com", "minRisk": "high"},
            )
        )["statusCode"]
        == 400
    )
    assert (
        alert_api.route(
            api_event(
                "POST",
                "/subscriptions",
                body={"email": "pilot@example.com", "regionIds": ["atlantis"]},
            )
        )["statusCode"]
        == 400
    )


def test_alert_handler_hides_unexpected_errors(alert_api, monkeypatch):
    def explode(event, **kwargs):
        del event, kwargs
        raise RuntimeError("boom")

    monkeypatch.setattr(alert_api, "route", explode)
    result = alert_api.handler({}, None)
    assert result["statusCode"] == 500


# --- GPSJam matching and cache ------------------------------------------

_BALTIC = region_by_id("baltic")
assert _BALTIC is not None


def _cell(lat: float, lon: float, resolution: int = 4) -> str:
    return h3.latlng_to_cell(lat, lon, resolution)


def _csv(*rows: tuple[str, int, int]) -> str:
    lines = ["hex,count_good_aircraft,count_bad_aircraft"]
    lines.extend(f"{hex_id},{good},{bad}" for hex_id, good, bad in rows)
    return "\n".join(lines) + "\n"


def test_h3_centroids_match_region_boxes_and_overlap_ignores_the_rest():
    inside_high = _cell(60.0, 20.0)
    inside_low = _cell(55.0, 12.0)
    outside_high = _cell(0.0, 0.0)
    fine_high = _cell(61.0, 21.0, 5)
    lat, lon = cell_centroid(inside_high)
    assert _BALTIC.bbox.contains(lat, lon)
    assert not _BALTIC.bbox.contains(*cell_centroid(outside_high))

    rows = parse_gpsjam_csv(
        _csv(
            (inside_high, 0, 10),
            (inside_low, 98, 2),
            (outside_high, 0, 10),
            (fine_high, 0, 10),
        )
    )
    overlaps = overlap_by_region(rows, SEED_REGIONS)
    # Two resolution-4 cells in the Baltic, one of them high. The equator cell
    # and the resolution-5 cell are not part of the fraction.
    assert overlaps["baltic"] == pytest.approx(0.5)
    assert overlaps["north-atlantic"] == 0.0
    assert paired_correlation([1.0, 0.5, 0.0], [0.0, 0.5, 1.0]) == pytest.approx(-1.0)
    assert paired_correlation([1.0, 1.0], [0.2, 0.4]) is None


def test_gzip_body_is_inflated_before_the_csv_is_parsed():
    """gpsjam.org gzips the file even when the client did not ask."""
    raw = _csv((_cell(60.0, 20.0), 0, 10)).encode("utf-8")
    text = decode_http_body(gzip.compress(raw), "gzip")
    rows = parse_gpsjam_csv(text)
    assert rows[0]["level"] == "high"
    assert decode_http_body(raw, "") == raw.decode("utf-8")


def test_gpsjam_cache_stores_a_good_file_once_and_rejects_a_bad_one():
    cache = FakeTextStore()
    calls: list[str] = []

    def fetch(url: str) -> str:
        calls.append(url)
        return _csv((_cell(60.0, 20.0), 0, 10))

    source = GpsjamCache(cache, fetch)
    day = date(2026, 10, 4)
    first = source.csv_text(day)
    second = source.csv_text(day)
    assert first == second
    assert calls == [daily_csv_url(day)]
    assert gpsjam_cache_key(day.isoformat()) in cache.objects

    def bad_fetch(url: str) -> str:
        del url
        return "not,a,gpsjam,file\n"

    empty = FakeTextStore()
    with pytest.raises(ValueError):
        GpsjamCache(empty, bad_fetch).csv_text(day)
    assert empty.objects == {}


def _high_event(day: str = "2026-10-04", *, flagged: bool = True) -> dict:
    return {
        "date": day,
        "anomalies": [
            {
                "date": day,
                "regionId": "baltic",
                "provider": "planetiq",
                "count": 35,
                "expected": 251,
                "ratio": 0.14,
                "z": -4.2,
                "flagged": flagged,
            }
        ],
        "gpsjamOverlap": {"baltic": 0.42},
        "streakDays": {anomaly_sk("baltic", "planetiq"): 5},
    }


def test_stub_without_a_file_leaves_overlap_at_zero(cross_checker):
    """Stub mode must not download. Overlap 0 cannot score High."""
    result = cross_checker.run(
        {
            "date": "2026-10-04",
            "anomalies": _high_event()["anomalies"],
            "streakDays": _high_event()["streakDays"],
        }
    )
    assert result["mode"] == "stub"
    assert result["results"][0]["gpsjamOverlap"] == 0.0
    assert result["results"][0]["risk"] == "Medium"
    assert result["notifications"] == []


def test_cross_checker_matches_a_cached_csv_and_correlates_the_window(cross_checker):
    inside_high = _cell(60.0, 20.0)
    inside_low = _cell(55.0, 12.0)
    outside_high = _cell(0.0, 0.0)
    day = date(2026, 10, 4)
    # Three cached days: overlap 0, 0.5, 1 against ratios 1, 0.5, 0.
    quiet = _csv((inside_low, 98, 2), (outside_high, 0, 10))
    mixed = _csv((inside_high, 0, 10), (inside_low, 98, 2), (outside_high, 0, 10))
    jammed = _csv((inside_high, 0, 10), (outside_high, 98, 2))
    cached = {
        gpsjam_cache_key("2026-10-02"): quiet,
        gpsjam_cache_key("2026-10-03"): mixed,
        gpsjam_cache_key("2026-10-04"): jammed,
    }
    counts = [
        {"pk": "baltic#planetiq", "date": "2026-10-02", "count": 10, "ratio": 1.0},
        {"pk": "baltic#planetiq", "date": "2026-10-03", "count": 10, "ratio": 0.5},
        {"pk": "baltic#planetiq", "date": "2026-10-04", "count": 10, "ratio": 0.0},
    ]
    store = detect_store(counts=counts)

    def fetch(url: str) -> str:
        raise AssertionError(url)

    source = GpsjamCache(FakeTextStore(cached), fetch)
    result = cross_checker.run(
        {
            "date": day.isoformat(),
            "anomalies": _high_event()["anomalies"],
            "streakDays": {anomaly_sk("baltic", "planetiq"): 2},
        },
        store=store,
        gpsjam=source,
    )
    row = result["results"][0]
    assert row["gpsjamOverlap"] == pytest.approx(1.0)
    assert row["correlation"] == pytest.approx(-1.0)
    assert row["risk"] == "High"
    stored = store.get_anomaly(day.isoformat(), anomaly_sk("baltic", "planetiq"))
    assert stored is not None
    assert stored["correlation"] == pytest.approx(-1.0)
    assert stored["gpsjamOverlap"] == pytest.approx(1.0)


def test_high_publish_dedupes_and_low_clears_the_flag(cross_checker, monkeypatch):
    monkeypatch.setenv("ALERT_TOPIC_ARN", "arn:aws:sns:us-east-1:123:alerts")
    monkeypatch.setattr(cross_checker, "stub_mode", lambda: False)
    store = detect_store()
    sns = FakeSns()
    first = cross_checker.run(_high_event(), store=store, sns=sns)
    assert first["mode"] == "aws"
    assert len(first["notifications"]) == 1
    assert first["notifications"][0]["risk"] == "High"
    assert len(sns.published) == 1
    attributes = sns.published[0]["MessageAttributes"]
    assert attributes["regionId"]["StringValue"] == "baltic"
    assert attributes["risk"]["StringValue"] == "High"
    assert sns.published[0]["TopicArn"].endswith(":alerts")
    saved = store.get_anomaly("2026-10-04", anomaly_sk("baltic", "planetiq"))
    assert saved is not None and saved["alerted"] is True
    # The Detector re-run does not copy ``alerted`` onto the event. The table does.
    again = cross_checker.run(_high_event(), store=store, sns=sns)
    assert again["notifications"] == []
    assert len(sns.published) == 1

    # Back to a normal day: the flag clears, and the GPSJam number stays put.
    cleared = cross_checker.run(_high_event(flagged=False), store=store, sns=sns)
    assert cleared["notifications"] == []
    quiet = store.get_anomaly("2026-10-04", anomaly_sk("baltic", "planetiq"))
    assert quiet is not None
    assert quiet["alerted"] is False
    assert quiet["risk"] == "Low"
    assert quiet["flagged"] is False
    assert quiet["gpsjamOverlap"] == pytest.approx(0.42)

    later_event = _high_event("2026-11-02")
    later_event["streakDays"] = {anomaly_sk("baltic", "planetiq"): 2}
    later = cross_checker.run(later_event, store=store, sns=sns)
    assert len(later["notifications"]) == 1
    assert len(sns.published) == 2


def test_an_ongoing_streak_does_not_email_the_next_day(cross_checker, monkeypatch):
    monkeypatch.setenv("ALERT_TOPIC_ARN", "arn:aws:sns:us-east-1:123:alerts")
    store = detect_store()
    sns = FakeSns()
    cross_checker.run(_high_event("2026-10-04"), store=store, sns=sns)
    nxt = _high_event("2026-10-05")
    nxt["streakDays"] = {anomaly_sk("baltic", "planetiq"): 6}
    second = cross_checker.run(nxt, store=store, sns=sns)
    assert second["notifications"] == []
    assert len(sns.published) == 1
    row = store.get_anomaly("2026-10-05", anomaly_sk("baltic", "planetiq"))
    assert row is not None and row["alerted"] is True


def test_low_risk_on_a_scored_row_clears_alerted(cross_checker):
    event = _high_event()
    event["anomalies"][0]["alerted"] = True
    event["anomalies"][0]["ratio"] = 1.02
    event["anomalies"][0]["z"] = 0.1
    event["gpsjamOverlap"] = {"baltic": 0.0}
    result = cross_checker.run(event)
    assert result["results"][0]["risk"] == "Low"
    assert result["results"][0]["alerted"] is False
    assert result["notifications"] == []


def test_hotspots_come_from_the_anomalies_table(alert_api):
    day = "2026-10-04"
    store = detect_store(
        anomalies=[
            {
                "date": day,
                "sk": "black-sea#spire",
                "regionId": "black-sea",
                "provider": "spire",
                "ratio": 0.2,
                "z": -3.0,
                "gpsjamOverlap": 0.3,
                "risk": "High",
                "summary": "Black Sea is down.",
                "flagged": True,
            },
            {
                "date": day,
                "sk": "baltic#planetiq",
                "regionId": "baltic",
                "provider": "planetiq",
                "ratio": 0.14,
                "z": -4.2,
                "gpsjamOverlap": 0.42,
                "risk": "High",
                "summary": "Baltic Sea is down.",
                "flagged": True,
            },
            {
                "date": day,
                "sk": "north-atlantic#planetiq",
                "regionId": "north-atlantic",
                "provider": "planetiq",
                "ratio": 1.0,
                "z": 0.2,
                "gpsjamOverlap": 0.0,
                "risk": "Low",
                "flagged": False,
            },
        ]
    )
    result = alert_api.route(api_event("GET", "/hotspots", query={"date": day}), store=store)
    assert result["statusCode"] == 200
    hotspots = response_body(result)["hotspots"]
    assert [row["regionId"] for row in hotspots] == ["baltic", "black-sea"]
    assert hotspots[0]["ratio"] == pytest.approx(0.14)
    assert hotspots[0]["gpsjamOverlap"] == pytest.approx(0.42)
    assert hotspots[0]["summary"] == "Baltic Sea is down."


def test_subscription_puts_the_row_and_subscribes_with_a_filter(alert_api, monkeypatch):
    monkeypatch.setenv("ALERT_TOPIC_ARN", "arn:aws:sns:us-east-1:123:alerts")
    store = detect_store()
    sns = FakeSns()
    created = alert_api.route(
        api_event(
            "POST",
            "/subscriptions",
            body={
                "email": "pilot@example.com",
                "regionIds": ["baltic", "black-sea"],
                "minRisk": "Medium",
            },
        ),
        store=store,
        sns=sns,
    )
    assert created["statusCode"] == 201
    body = response_body(created)
    assert body["confirmed"] is False
    assert body["snsSubscriptionArn"] == "PendingConfirmation"
    assert len(sns.subscriptions) == 1
    call = sns.subscriptions[0]
    assert call["Protocol"] == "email"
    assert call["Endpoint"] == "pilot@example.com"
    assert call["TopicArn"].endswith(":alerts")
    policy = json.loads(call["Attributes"]["FilterPolicy"])
    assert policy == {"regionId": ["baltic", "black-sea"], "risk": ["Medium", "High"]}
    assert call["Attributes"]["FilterPolicyScope"] == "MessageAttributes"
    stored = store.subscriptions.rows()
    assert stored[0]["email"] == "pilot@example.com"
    assert stored[0]["confirmed"] is False
    assert stored[0]["minRisk"] == "Medium"


def test_bedrock_summary_replaces_the_placeholder_and_falls_back(cross_checker, monkeypatch):
    monkeypatch.setenv("ENABLE_BEDROCK", "1")
    monkeypatch.setenv("ALERT_TOPIC_ARN", "arn:aws:sns:us-east-1:123:alerts")
    written = "The Baltic Sea ratio is 0.14. GPSJam overlap agrees, so the risk is High."
    ok = cross_checker.run(_high_event(), bedrock=FakeBedrock(text=written), sns=FakeSns())
    assert ok["results"][0]["summary"] == written
    assert ok["notifications"][0]["summary"] == written

    failed = cross_checker.run(
        _high_event(),
        bedrock=FakeBedrock(error=RuntimeError("model denied")),
        sns=FakeSns(),
    )
    assert "Baltic Sea" in failed["results"][0]["summary"]
    assert failed["results"][0]["summary"] != written
    assert failed["notifications"][0]["summary"] == failed["results"][0]["summary"]


def _publish_site():
    path = ROOT / "scripts" / "publish_site.py"
    spec = importlib.util.spec_from_file_location("publish_site", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_publish_site_prints_keys_and_refuses_to_guess_a_bucket():
    printed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "publish_site.py")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "config.js" in printed.stdout
    assert "index.html" in printed.stdout
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"WEBSITE_BUCKET", "API_BASE_URL"}
    }
    refused = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "publish_site.py"), "--write"],
        capture_output=True,
        text=True,
        env=environment,
    )
    assert refused.returncode != 0
    assert "WEBSITE_BUCKET" in refused.stderr
    site = _publish_site()
    assert 'window.GNSSIW_API_BASE = "https://example.amazonaws.com/Prod"' in site.config_js(
        "https://example.amazonaws.com/Prod/"
    )
    with pytest.raises(ValueError):
        site.config_js("javascript:alert(1)")
