"""FastAPI Cloud Run server for the GNSS Interference Watch live demo.

Serves the Leaflet map from ``alert-show/web/`` and the OpenAPI routes using
the same request-handler and Alert API logic as the Lambdas. Seeded
September–October 2026 days stay in memory. Live UCAR ``bfrPrf`` days, when
``LIVE_COUNTS_DIR`` or ``LIVE_COUNTS_BUCKET`` is set, are scored with the
same Detector and Cross-checker and merged into that store.
"""

from __future__ import annotations

import json
import threading
from calendar import monthrange
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from cloudrun.bufr_counts import LIVE_PRODUCT, SOURCE_LIVE, SOURCE_SEEDED
from cloudrun.handlers import ROOT, alert_api, request_handler
from cloudrun.live_demo import apply_live_days, day_source, default_demo_date
from cloudrun.live_store import open_live_store
from cloudrun.seed import DEMO_DATE, SEED_END, SEED_START, build_demo_store
from gnssiw.store import DetectStore

WEB_ROOT = ROOT / "alert-show" / "web"

_STORE: DetectStore | None = None
_META: dict[str, Any] = {}
_LOCK = threading.Lock()


def get_store() -> DetectStore:
    if _STORE is None:
        raise RuntimeError("demo store is not ready")
    return _STORE


def get_meta() -> dict[str, Any]:
    return dict(_META)


def live_dates() -> list[str]:
    return list(_META.get("liveDates") or [])


def current_default_date() -> str:
    return default_demo_date(live_dates(), DEMO_DATE)


def _config_js() -> str:
    payload = {
        "defaultDate": current_default_date(),
        "seededFrom": SEED_START.isoformat(),
        "seededTo": SEED_END.isoformat(),
        "liveDates": live_dates(),
        "liveFrom": _META.get("liveFrom"),
        "liveTo": _META.get("liveTo"),
        "sourceLive": SOURCE_LIVE,
        "sourceSeeded": SOURCE_SEEDED,
        "product": LIVE_PRODUCT,
    }
    return (
        "// Same-origin Cloud Run demo. The map treats an empty base as this host.\n"
        'window.GNSSIW_API_BASE = "";\n'
        f"window.GNSSIW_DEMO = {json.dumps(payload)};\n"
    )


def _proxy_event(
    method: str,
    resource: str,
    *,
    body: Any = None,
    query: dict[str, str] | None = None,
    path_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "httpMethod": method,
        "resource": resource,
        "path": resource,
        "queryStringParameters": query,
        "pathParameters": path_params,
        "body": None if body is None else json.dumps(body),
    }


def _from_lambda(result: dict[str, Any]) -> JSONResponse:
    payload = json.loads(str(result.get("body") or "{}"))
    return JSONResponse(status_code=int(result["statusCode"]), content=payload)


def _annotate_timeseries(result: dict[str, Any]) -> JSONResponse:
    payload = json.loads(str(result.get("body") or "{}"))
    if int(result["statusCode"]) == 200:
        dates = set(live_dates())
        for point in payload.get("points") or []:
            point["source"] = day_source(str(point.get("date")), dates)
        payload["source"] = day_source(str(payload.get("to") or ""), dates)
    return JSONResponse(status_code=int(result["statusCode"]), content=payload)


def _annotate_hotspots(result: dict[str, Any]) -> JSONResponse:
    payload = json.loads(str(result.get("body") or "{}"))
    if int(result["statusCode"]) == 200:
        source = day_source(str(payload.get("date") or ""), set(live_dates()))
        payload["source"] = source
        if source == SOURCE_LIVE:
            payload["product"] = LIVE_PRODUCT
    return JSONResponse(status_code=int(result["statusCode"]), content=payload)


def _query_map(request: Request) -> dict[str, str]:
    return {key: value for key, value in request.query_params.items()}


async def _json_body(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload


def _demo_index() -> str:
    html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
    default = current_default_date()
    parsed = date.fromisoformat(default)
    last_day = monthrange(parsed.year, parsed.month)[1]
    html = (
        html.replace("November 2026", parsed.strftime("%B %Y"))
        .replace('max="30" value="30"', f'max="{last_day}" value="{parsed.day}"')
        .replace("2026-11-30", default)
    )
    note = (
        '<p id="source-note">Seeded demo days cover September–October 2026. '
        "Live days, when loaded, come from UCAR bfrPrf counts.</p>"
    )
    return html.replace("</header>", f"</header>\n    {note}", 1)


def _demo_app_js() -> str:
    script = (WEB_ROOT / "app.js").read_text(encoding="utf-8")
    default = current_default_date()
    month_start = default[:8] + "01"
    script = script.replace(
        'const API_BASE = (params.get("api") || window.GNSSIW_API_BASE || "").replace(/\\/$/, "");',
        'const API_BASE = (params.get("api") || window.GNSSIW_API_BASE || window.location.origin)'
        '.replace(/\\/$/, "");',
    )
    script = script.replace(
        'const selectedMonth = new Date("2026-11-01T00:00:00Z");',
        f'const selectedMonth = new Date("{month_start}T00:00:00Z");',
    )
    script = script.replace(
        "    statusEl.textContent = `Live readings for ${dateStr}.`;",
        "    const source = (window.GNSSIW_DEMO && (window.GNSSIW_DEMO.liveDates || [])"
        ".includes(dateStr))\n"
        '      ? "Live UCAR bfrPrf"\n'
        '      : "Seeded demo data";\n'
        "    statusEl.textContent = `${source} for ${dateStr}.`;",
    )
    script = script.replace(
        "    statusEl.textContent = `No Spire data or flagged hotspots for ${dateStr}.`;",
        "    const source = (window.GNSSIW_DEMO && (window.GNSSIW_DEMO.liveDates || [])"
        ".includes(dateStr))\n"
        '      ? "Live UCAR bfrPrf"\n'
        "      : ((window.GNSSIW_DEMO && dateStr >= window.GNSSIW_DEMO.seededFrom && "
        "dateStr <= window.GNSSIW_DEMO.seededTo)\n"
        '        ? "Seeded demo data"\n'
        '        : "No data");\n'
        "    statusEl.textContent = `${source} for ${dateStr}.`;",
    )
    return script


def _demo_planner(store: DetectStore):
    """Accept a backfill immediately: the demo already holds the scored days."""

    def planner(payloads: Any) -> int:
        batch = list(payloads)
        if not batch:
            return 0
        job_id = str(batch[0]["jobId"])
        store.update_job(
            job_id,
            status="done",
            filesDone=len(batch),
            filesTotal=len(batch),
        )
        return len(batch)

    return planner


def rebuild_store() -> None:
    global _STORE, _META
    store = build_demo_store()
    meta = apply_live_days(store)
    _STORE = store
    _META = meta


def refresh_live_if_needed() -> None:
    """Reload when the compact store's manifest timestamp has moved."""
    live = open_live_store()
    if live is None:
        return
    try:
        updated = live.read_manifest().get("updatedAt")
    except Exception:
        return
    if updated and updated != _META.get("manifestUpdatedAt"):
        with _LOCK:
            if updated != _META.get("manifestUpdatedAt"):
                rebuild_store()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    rebuild_store()
    yield


app = FastAPI(
    title="GNSS Interference Watch",
    description="Cloud Run live demo of the CS 310 GNSS Interference Watch API.",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, Any]:
    refresh_live_if_needed()
    return {
        "status": "ok",
        "demoDate": DEMO_DATE,
        "defaultDate": current_default_date(),
        "seededFrom": SEED_START.isoformat(),
        "seededTo": SEED_END.isoformat(),
        "liveDates": live_dates(),
        "liveFrom": _META.get("liveFrom"),
        "liveTo": _META.get("liveTo"),
        "sourceLive": SOURCE_LIVE,
        "sourceSeeded": SOURCE_SEEDED,
        "product": LIVE_PRODUCT,
    }


@app.get("/days")
def days() -> dict[str, Any]:
    refresh_live_if_needed()
    live = live_dates()
    return {
        "defaultDate": current_default_date(),
        "seeded": {
            "from": SEED_START.isoformat(),
            "to": SEED_END.isoformat(),
            "source": SOURCE_SEEDED,
        },
        "live": {
            "from": live[0] if live else None,
            "to": live[-1] if live else None,
            "dates": live,
            "source": SOURCE_LIVE,
            "product": LIVE_PRODUCT,
        },
    }


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/config.js")
def config_js() -> Response:
    refresh_live_if_needed()
    return Response(content=_config_js(), media_type="application/javascript; charset=utf-8")


@app.get("/")
def index() -> Response:
    refresh_live_if_needed()
    return Response(content=_demo_index(), media_type="text/html; charset=utf-8")


@app.get("/index.html")
def index_html() -> Response:
    return index()


@app.get("/app.js")
def app_js() -> Response:
    refresh_live_if_needed()
    return Response(content=_demo_app_js(), media_type="application/javascript; charset=utf-8")


@app.get("/styles.css")
def styles() -> FileResponse:
    return FileResponse(WEB_ROOT / "styles.css", media_type="text/css; charset=utf-8")


@app.get("/regions.json")
def regions_json() -> FileResponse:
    return FileResponse(WEB_ROOT / "regions.json", media_type="application/json")


@app.get("/regions")
def list_regions() -> JSONResponse:
    refresh_live_if_needed()
    return _from_lambda(request_handler.route(_proxy_event("GET", "/regions"), store=get_store()))


@app.post("/regions")
async def create_region(request: Request) -> JSONResponse:
    body = await _json_body(request)
    if body is None:
        return JSONResponse(status_code=400, content={"message": "body is not valid JSON"})
    return _from_lambda(
        request_handler.route(_proxy_event("POST", "/regions", body=body), store=get_store())
    )


@app.get("/regions/{region_id}/timeseries")
def region_timeseries(region_id: str, request: Request) -> JSONResponse:
    refresh_live_if_needed()
    return _annotate_timeseries(
        request_handler.route(
            _proxy_event(
                "GET",
                "/regions/{id}/timeseries",
                query=_query_map(request),
                path_params={"id": region_id},
            ),
            store=get_store(),
        )
    )


@app.get("/hotspots")
def hotspots(request: Request) -> JSONResponse:
    refresh_live_if_needed()
    return _annotate_hotspots(
        alert_api.route(
            _proxy_event("GET", "/hotspots", query=_query_map(request)),
            store=get_store(),
        )
    )


@app.post("/analyses")
async def start_analysis(request: Request) -> JSONResponse:
    body = await _json_body(request)
    if body is None:
        return JSONResponse(status_code=400, content={"message": "body is not valid JSON"})
    store = get_store()
    return _from_lambda(
        request_handler.route(
            _proxy_event("POST", "/analyses", body=body),
            store=store,
            planner=_demo_planner(store),
        )
    )


@app.get("/analyses/{job_id}")
def get_analysis(job_id: str) -> JSONResponse:
    return _from_lambda(
        request_handler.route(
            _proxy_event("GET", "/analyses/{id}", path_params={"id": job_id}),
            store=get_store(),
        )
    )


@app.post("/subscriptions")
async def create_subscription(request: Request) -> JSONResponse:
    body = await _json_body(request)
    if body is None:
        return JSONResponse(status_code=400, content={"message": "body is not valid JSON"})
    return _from_lambda(
        alert_api.route(
            _proxy_event("POST", "/subscriptions", body=body),
            store=get_store(),
        )
    )
