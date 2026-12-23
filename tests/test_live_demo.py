"""Cloud Run demo serving of compact live UCAR days beside the seeded window."""

import json
from pathlib import Path

from cloudrun.bufr_counts import SOURCE_LIVE, SOURCE_SEEDED
from cloudrun.live_store import DirectoryBackend, LiveCountsStore
from cloudrun.seed import DEMO_DATE
from fastapi.testclient import TestClient

from gnssiw.detection import expected_profiles
from gnssiw.keys import daily_counts_pk
from gnssiw.models import PROVIDERS
from gnssiw.regions import SEED_REGIONS

LIVE_DAY = "2026-12-22"
GPSJAM_CSV = """hex,count_good_aircraft,count_bad_aircraft
8408c05ffffffff,10,1
"""


def _write_live_day(root: Path) -> None:
    store = LiveCountsStore(DirectoryBackend(root))
    counts = []
    for region in SEED_REGIONS:
        for provider in PROVIDERS:
            expected = expected_profiles(
                provider, region.area_km2, center_lat=region.bbox.center_lat
            )
            if expected <= 0:
                continue
            counts.append(
                {
                    "pk": daily_counts_pk(region.region_id, provider),
                    "date": LIVE_DAY,
                    "count": 7 if region.region_id == "baltic" else 21,
                    "expected": expected,
                    "provider": provider,
                    "regionId": region.region_id,
                    "source": SOURCE_LIVE,
                    "product": "bfrPrf",
                }
            )
    store.write_day(
        {
            "date": LIVE_DAY,
            "source": SOURCE_LIVE,
            "product": "bfrPrf",
            "providers": {
                "planetiq": {"counts": {}},
                "spire": {"counts": {}},
                "cosmic2": {"counts": {}},
            },
            "counts": counts,
            "gpsjamOverlap": {
                "baltic": 0.08,
                "black-sea": 0.26,
                "north-atlantic": 0.0,
                "north-pacific": 0.0,
            },
        }
    )
    store.write_gpsjam(LIVE_DAY, GPSJAM_CSV)
    store.write_manifest({"dates": [LIVE_DAY], "updatedAt": "2026-12-23T00:00:00+00:00"})


def test_demo_serves_live_ucar_counts_and_keeps_seeded_october(tmp_path, monkeypatch):
    _write_live_day(tmp_path)
    monkeypatch.setenv("LIVE_COUNTS_DIR", str(tmp_path))
    monkeypatch.delenv("LIVE_COUNTS_BUCKET", raising=False)

    from cloudrun.app import app

    with TestClient(app) as client:
        health = client.get("/health")
        days = client.get("/days")
        live = client.get(
            "/regions/baltic/timeseries",
            params={"provider": "spire", "from": LIVE_DAY, "to": LIVE_DAY},
        )
        seeded = client.get(
            "/regions/baltic/timeseries",
            params={"provider": "spire", "from": DEMO_DATE, "to": DEMO_DATE},
        )
        hotspots = client.get("/hotspots", params={"date": LIVE_DAY})
        page = client.get("/")
        script = client.get("/app.js")
        config = client.get("/config.js")

    assert health.status_code == 200
    body = health.json()
    assert body["demoDate"] == DEMO_DATE
    assert LIVE_DAY in body["liveDates"]
    assert body["defaultDate"] == LIVE_DAY
    assert body["product"] == "bfrPrf"

    assert days.status_code == 200
    catalog = days.json()
    assert catalog["live"]["source"] == SOURCE_LIVE
    assert catalog["seeded"]["source"] == SOURCE_SEEDED
    assert LIVE_DAY in catalog["live"]["dates"]

    assert live.status_code == 200
    point = live.json()["points"][0]
    assert point["date"] == LIVE_DAY
    assert point["count"] == 7
    assert point["source"] == SOURCE_LIVE
    assert point["ratio"] is not None

    assert seeded.status_code == 200
    seed_point = seeded.json()["points"][0]
    assert seed_point["date"] == DEMO_DATE
    assert seed_point["source"] == SOURCE_SEEDED
    assert seed_point["ratio"] < 0.5

    assert hotspots.status_code == 200
    assert hotspots.json()["source"] == SOURCE_LIVE
    assert hotspots.json()["product"] == "bfrPrf"

    assert LIVE_DAY in page.text
    assert "Live UCAR bfrPrf" in script.text
    assert "Seeded demo data" in script.text
    assert "GNSSIW_DEMO" in config.text
    demo = json.loads(config.text.split("window.GNSSIW_DEMO = ", 1)[1].rstrip(";\n"))
    assert LIVE_DAY in demo["liveDates"]
