"""Cloud Run FastAPI demo: health, map assets, OpenAPI routes, and seeded flags."""

from cloudrun.app import app
from cloudrun.seed import DEMO_DATE
from fastapi.testclient import TestClient


def _client() -> TestClient:
    return TestClient(app)


def test_health_ok():
    with _client() as client:
        response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["demoDate"] == DEMO_DATE


def test_map_and_config_are_same_origin():
    with _client() as client:
        page = client.get("/")
        config = client.get("/config.js")
        script = client.get("/app.js")
        regions = client.get("/regions.json")
        styles = client.get("/styles.css")
    assert page.status_code == 200
    assert "GNSS Interference Watch" in page.text
    assert DEMO_DATE in page.text
    assert "October 2026" in page.text
    assert config.status_code == 200
    assert 'window.GNSSIW_API_BASE = "";' in config.text
    assert script.status_code == 200
    assert "window.location.origin" in script.text
    assert "2026-10-01" in script.text
    assert regions.status_code == 200
    assert styles.status_code == 200


def test_list_seed_regions():
    with _client() as client:
        response = client.get("/regions")
    assert response.status_code == 200
    ids = [region["id"] for region in response.json()["regions"]]
    assert ids == ["baltic", "black-sea", "north-atlantic", "north-pacific"]


def test_baltic_spire_timeseries_is_scored():
    with _client() as client:
        response = client.get(
            "/regions/baltic/timeseries",
            params={"provider": "spire", "from": "2026-10-01", "to": DEMO_DATE},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["regionId"] == "baltic"
    assert body["provider"] == "spire"
    point = next(item for item in body["points"] if item["date"] == DEMO_DATE)
    assert point["ratio"] is not None
    assert point["ratio"] < 0.5
    assert point["z"] is not None
    assert point["z"] <= -2


def test_hotspots_flag_baltic_and_black_sea_on_demo_date():
    with _client() as client:
        response = client.get("/hotspots", params={"date": DEMO_DATE})
        atlantic = client.get(
            "/regions/north-atlantic/timeseries",
            params={"provider": "spire", "from": DEMO_DATE, "to": DEMO_DATE},
        )
        pacific = client.get(
            "/regions/north-pacific/timeseries",
            params={"provider": "spire", "from": DEMO_DATE, "to": DEMO_DATE},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["date"] == DEMO_DATE
    flagged = {row["regionId"] for row in body["hotspots"]}
    assert "baltic" in flagged
    assert "black-sea" in flagged
    assert "north-atlantic" not in flagged
    assert "north-pacific" not in flagged
    baltic = next(row for row in body["hotspots"] if row["regionId"] == "baltic")
    assert baltic["risk"] in {"Medium", "High"}
    assert abs(atlantic.json()["points"][0]["ratio"] - 1.0) < 0.2
    assert abs(pacific.json()["points"][0]["ratio"] - 1.0) < 0.2


def test_analyses_and_subscriptions():
    with _client() as client:
        created = client.post(
            "/analyses",
            json={"from": "2026-10-01", "to": "2026-10-04", "providers": ["spire"]},
        )
        assert created.status_code == 202
        job_id = created.json()["jobId"]
        fetched = client.get(f"/analyses/{job_id}")
        missing = client.get("/analyses/job-missing")
        subscribed = client.post(
            "/subscriptions",
            json={"email": "demo@example.com", "regionIds": ["baltic"], "minRisk": "High"},
        )
        bad_email = client.post("/subscriptions", json={"email": "not-an-email"})
    assert fetched.status_code == 200
    assert fetched.json()["jobId"] == job_id
    assert fetched.json()["status"] in {"queued", "running", "done"}
    assert missing.status_code == 404
    assert subscribed.status_code == 201
    assert subscribed.json()["confirmed"] is False
    assert subscribed.json()["email"] == "demo@example.com"
    assert bad_email.status_code == 400
