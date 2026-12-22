"""FastAPI Cloud Run server for the GNSS Interference Watch live demo.

Serves the Leaflet map from ``alert-show/web/`` and the OpenAPI routes using
the same request-handler and Alert API logic as the Lambdas. Data lives in an
in-memory store that is scored on startup with the real Detector and
Cross-checker.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from cloudrun.handlers import ROOT, alert_api, request_handler
from cloudrun.seed import DEMO_DATE, build_demo_store
from gnssiw.store import DetectStore

WEB_ROOT = ROOT / "alert-show" / "web"
CONFIG_JS = (
    "// Same-origin Cloud Run demo. The map treats an empty base as this host.\n"
    'window.GNSSIW_API_BASE = "";\n'
)

_STORE: DetectStore | None = None


def get_store() -> DetectStore:
    if _STORE is None:
        raise RuntimeError("demo store is not ready")
    return _STORE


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
    return (
        html.replace("November 2026", "October 2026")
        .replace('max="30" value="30"', 'max="31" value="4"')
        .replace("2026-11-30", DEMO_DATE)
    )


def _demo_app_js() -> str:
    script = (WEB_ROOT / "app.js").read_text(encoding="utf-8")
    script = script.replace(
        'const API_BASE = (params.get("api") || window.GNSSIW_API_BASE || "").replace(/\\/$/, "");',
        'const API_BASE = (params.get("api") || window.GNSSIW_API_BASE || window.location.origin)'
        '.replace(/\\/$/, "");',
    )
    return script.replace(
        'const selectedMonth = new Date("2026-11-01T00:00:00Z");',
        'const selectedMonth = new Date("2026-10-01T00:00:00Z");',
    )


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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _STORE
    _STORE = build_demo_store()
    yield


app = FastAPI(
    title="GNSS Interference Watch",
    description="Cloud Run live demo of the CS 310 GNSS Interference Watch API.",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "demoDate": DEMO_DATE}


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/config.js")
def config_js() -> Response:
    return Response(content=CONFIG_JS, media_type="application/javascript; charset=utf-8")


@app.get("/")
def index() -> Response:
    return Response(content=_demo_index(), media_type="text/html; charset=utf-8")


@app.get("/index.html")
def index_html() -> Response:
    return index()


@app.get("/app.js")
def app_js() -> Response:
    return Response(content=_demo_app_js(), media_type="application/javascript; charset=utf-8")


@app.get("/styles.css")
def styles() -> FileResponse:
    return FileResponse(WEB_ROOT / "styles.css", media_type="text/css; charset=utf-8")


@app.get("/regions.json")
def regions_json() -> FileResponse:
    return FileResponse(WEB_ROOT / "regions.json", media_type="application/json")


@app.get("/regions")
def list_regions() -> JSONResponse:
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
    return _from_lambda(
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
    return _from_lambda(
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
