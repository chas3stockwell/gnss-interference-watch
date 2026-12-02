"""Request-handler Lambda (Part 2 · Detect). API Gateway REST proxy.

Routes owned by Detect:

* ``GET /regions``
* ``POST /regions``
* ``GET /regions/{id}/timeseries``
* ``POST /analyses``
* ``GET /analyses/{id}``

``/hotspots`` and ``/subscriptions`` are the Alert & Show function. Status
codes match ``docs/openapi.yaml``.

The handler reads and writes the Regions, DailyCounts, and Jobs tables through
:class:`gnssiw.store.DetectStore` as soon as the table environment variables
are set and ``GNSSIW_STUB`` is ``0``. Without them it falls back to the four
seed regions, an empty timeseries, and a job that lives only for the length of
the call, which is what keeps ``sam local invoke`` and the tests off AWS.
Tests inject ``regions=``, ``jobs=``, ``store=``, and ``planner=`` instead.

``POST /analyses`` is the backfill: it stores the job, then invokes the Planner
once per day in the range with that ``jobId`` so the Reader can report progress
against it. The invocations are asynchronous (``InvocationType="Event"``) — a
120-day range is 120 calls, and the API request must not wait for the listings.
"""

import json
import logging
import os
import re
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from gnssiw.dates import inclusive_days, parse_iso_date, ranges_overlap
from gnssiw.keys import daily_counts_pk
from gnssiw.models import PROVIDERS, BoundingBox, Region
from gnssiw.regions import SEED_REGIONS, approximate_area_km2, region_by_id
from gnssiw.responses import BodyError, parse_body, query_params, response
from gnssiw.runtime import stub_mode
from gnssiw.store import DetectStore

logger = logging.getLogger(__name__)

# A typo that asks for a decade of backfill would enqueue a large download.
# October 2026 is 31 days; 120 leaves room for a season of warmup.
MAX_ANALYSIS_DAYS = 120
PLANNER_FUNCTION_ENV = "PLANNER_FUNCTION"
_SLUG = re.compile(r"[^a-z0-9]+")

_LAMBDA_CLIENT: Any = None


def default_store() -> DetectStore | None:
    """The configured tables, or ``None`` in stub mode / without the env vars."""
    if stub_mode():
        return None
    return DetectStore.from_env()


def analysis_days(start: date, end: date) -> list[str]:
    """Every UTC day in the inclusive range, oldest first."""
    span = inclusive_days(start, end)
    return [(start + timedelta(days=offset)).isoformat() for offset in range(span)]


def invoke_planner(payloads: Iterable[dict[str, Any]], *, function_name: str | None = None) -> int:
    """Fire one asynchronous Planner invocation per payload. Returns the count.

    boto3 is imported here, not at module scope, so the tests and CI run
    without it.
    """
    global _LAMBDA_CLIENT
    name = function_name or os.environ.get(PLANNER_FUNCTION_ENV, "")
    if not name:
        raise RuntimeError(f"{PLANNER_FUNCTION_ENV} is not configured")
    if _LAMBDA_CLIENT is None:
        import boto3

        _LAMBDA_CLIENT = boto3.client("lambda")
    sent = 0
    for payload in payloads:
        _LAMBDA_CLIENT.invoke(
            FunctionName=name,
            InvocationType="Event",
            Payload=json.dumps(payload).encode("utf-8"),
        )
        sent += 1
    return sent


def route(
    event: dict[str, Any],
    *,
    regions: list[Region] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    store: DetectStore | None = None,
    planner: Any = None,
) -> dict[str, Any]:
    """Dispatch one proxy event.

    ``regions`` and ``jobs`` override the store, which is how the tests pin a
    region list or a running job. ``planner`` replaces :func:`invoke_planner`.
    """
    method = str(event.get("httpMethod") or "").upper()
    resource = str(event.get("resource") or event.get("path") or "")
    try:
        # Resolved per route so a job call does not scan the Regions table.
        if method == "GET" and resource == "/regions":
            return _get_regions(_regions(store, regions))
        if method == "POST" and resource == "/regions":
            return _post_region(event, _regions(store, regions), store)
        if method == "GET" and resource == "/regions/{id}/timeseries":
            return _get_timeseries(event, _regions(store, regions), store)
        if method == "POST" and resource == "/analyses":
            return _post_analysis(event, _open_jobs(store, jobs), store, planner)
        if method == "GET" and resource == "/analyses/{id}":
            return _get_analysis(event, jobs, store)
    except BodyError as exc:
        return response(400, {"message": str(exc)})
    return response(404, {"message": "not found"})


def _regions(store: DetectStore | None, override: Sequence[Region] | None) -> list[Region]:
    if override is not None:
        return list(override)
    if store is None:
        return list(SEED_REGIONS)
    stored = store.list_regions()
    # An un-seeded table should not make the map look empty; see
    # ``python scripts/seed_regions.py --write``.
    return stored or list(SEED_REGIONS)


def _open_jobs(
    store: DetectStore | None,
    override: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if override is not None:
        return [dict(job) for job in override]
    if store is None:
        return []
    return store.open_jobs()


def _get_regions(regions: list[Region]) -> dict[str, Any]:
    return response(200, {"regions": [region.to_api() for region in regions]})


def _require_float(body: dict[str, Any], field: str) -> float:
    if field not in body:
        raise BodyError(f"{field} is required")
    try:
        return float(body[field])
    except (TypeError, ValueError) as exc:
        raise BodyError(f"{field} must be a number") from exc


def _post_region(
    event: dict[str, Any],
    regions: list[Region],
    store: DetectStore | None,
) -> dict[str, Any]:
    body = parse_body(event)
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        raise BodyError("name is required")
    box = BoundingBox(
        min_lat=_require_float(body, "minLat"),
        max_lat=_require_float(body, "maxLat"),
        min_lon=_require_float(body, "minLon"),
        max_lon=_require_float(body, "maxLon"),
    )
    try:
        box.validate()
    except ValueError as exc:
        raise BodyError(str(exc)) from exc
    slug = _SLUG.sub("-", name.strip().lower()).strip("-")
    if not slug:
        raise BodyError("name is required")
    region_id = f"custom-{slug}"
    if any(region.region_id == region_id for region in regions):
        raise BodyError(f"region already exists: {region_id}")
    # A custom box may overlap a watched one — a sub-box such as the Gulf of
    # Bothnia inside the Baltic is a useful thing to ask for. The Reader tags a
    # profile with the first matching box and ``gnssiw.store.seed_order`` puts
    # the seed regions first, so the overlap narrows the custom region's counts
    # instead of hiding the seed region's.
    created = Region(
        region_id=region_id,
        name=name.strip(),
        bbox=box,
        type="custom",
        area_km2=approximate_area_km2(box),
    )
    if store is not None:
        store.put_region(created)
    else:
        logger.info("stub mode: region %s not persisted", created.region_id)
    return response(201, created.to_api())


def _path_id(event: dict[str, Any]) -> str:
    params = event.get("pathParameters") or {}
    region_id = params.get("id")
    if not isinstance(region_id, str) or not region_id:
        raise BodyError("id is required")
    return region_id


def _get_timeseries(
    event: dict[str, Any],
    regions: list[Region],
    store: DetectStore | None,
) -> dict[str, Any]:
    region_id = _path_id(event)
    if region_by_id(region_id, tuple(regions)) is None:
        return response(404, {"message": f"region not found: {region_id}"})
    query = query_params(event)
    if not query.get("provider") or not query.get("from") or not query.get("to"):
        raise BodyError("provider, from, and to are required")
    provider = query["provider"]
    if provider not in PROVIDERS:
        raise BodyError("provider must be one of planetiq, spire, cosmic2")
    try:
        start = parse_iso_date(query["from"])
        end = parse_iso_date(query["to"])
        inclusive_days(start, end)
    except ValueError as exc:
        raise BodyError(str(exc)) from exc
    points: list[dict[str, Any]] = []
    if store is not None:
        rows = store.query_counts(
            daily_counts_pk(region_id, provider),
            start.isoformat(),
            end.isoformat(),
        )
        points = [_point(row) for row in rows if row.get("count") is not None]
    return response(
        200,
        {
            "regionId": region_id,
            "provider": provider,
            "from": start.isoformat(),
            "to": end.isoformat(),
            "points": points,
        },
    )


def _point(row: dict[str, Any]) -> dict[str, Any]:
    """One DailyCounts row as a timeseries point.

    ``expected``, ``ratio``, and ``z`` are the Detector's; they are null until
    it has scored that day.
    """
    expected = row.get("expected")
    ratio = row.get("ratio")
    return {
        "date": str(row["date"]),
        "count": int(row["count"]),
        "expected": None if expected is None else float(expected),
        "ratio": None if ratio is None else float(ratio),
        "z": None if row.get("z") is None else float(row["z"]),
    }


def _parse_range(body: dict[str, Any]) -> tuple[date, date]:
    try:
        start = parse_iso_date(body.get("from"))
        end = parse_iso_date(body.get("to"))
    except ValueError as exc:
        raise BodyError(str(exc)) from exc
    try:
        span = inclusive_days(start, end)
    except ValueError as exc:
        raise BodyError(str(exc)) from exc
    if span > MAX_ANALYSIS_DAYS:
        raise BodyError(f"date range must be {MAX_ANALYSIS_DAYS} days or fewer")
    return start, end


def _providers(body: dict[str, Any]) -> list[str]:
    requested = body.get("providers", list(PROVIDERS))
    if not isinstance(requested, list) or not requested:
        raise BodyError("providers must be a non-empty list")
    unknown = [provider for provider in requested if provider not in PROVIDERS]
    if unknown:
        raise BodyError(f"unknown providers: {unknown}")
    return list(requested)


def _overlapping_job(
    jobs: list[dict[str, Any]],
    start: date,
    end: date,
) -> dict[str, Any] | None:
    for job in jobs:
        if job.get("status") not in ("queued", "running"):
            continue
        job_start = parse_iso_date(job["from"])
        job_end = parse_iso_date(job["to"])
        if ranges_overlap(start, end, job_start, job_end):
            return job
    return None


def _post_analysis(
    event: dict[str, Any],
    jobs: list[dict[str, Any]],
    store: DetectStore | None,
    planner: Any,
) -> dict[str, Any]:
    body = parse_body(event)
    start, end = _parse_range(body)
    providers = _providers(body)
    conflict = _overlapping_job(jobs, start, end)
    if conflict is not None:
        return response(
            409,
            {
                "message": "an overlapping analysis is already running",
                "jobId": conflict["jobId"],
            },
        )
    days = analysis_days(start, end)
    job = {
        "jobId": f"job-{uuid.uuid4().hex[:12]}",
        "status": "queued",
        "from": start.isoformat(),
        "to": end.isoformat(),
        "providers": providers,
        "filesDone": 0,
        # The Planner adds the tickets it enqueued; one listing per day and
        # provider is still unknown here.
        "filesTotal": 0,
    }
    if store is None and planner is None:
        logger.info("stub mode: analysis %s not started (%s days)", job["jobId"], len(days))
        return response(202, job)

    if store is not None:
        store.put_job({**job, "days": len(days), "created": datetime.now(UTC).isoformat()})
    fan_out = invoke_planner if planner is None else planner
    payloads = [
        {"date": day, "providers": providers, "jobId": job["jobId"], "source": "analyses"}
        for day in days
    ]
    try:
        sent = fan_out(payloads)
    except Exception:
        logger.exception("planner fan-out failed for %s", job["jobId"])
        if store is not None:
            store.update_job(job["jobId"], status="failed")
        return response(502, {"message": "could not start the analysis", "jobId": job["jobId"]})
    logger.info("analysis %s: %s planner invocations", job["jobId"], sent)
    return response(202, job)


def _get_analysis(
    event: dict[str, Any],
    jobs: Sequence[dict[str, Any]] | None,
    store: DetectStore | None,
) -> dict[str, Any]:
    job_id = _path_id(event)
    match: dict[str, Any] | None = None
    if jobs is not None:
        match = next((dict(job) for job in jobs if job.get("jobId") == job_id), None)
    elif store is not None:
        match = store.get_job(job_id)
    if match is None:
        return response(404, {"message": f"job not found: {job_id}"})
    return response(
        200,
        {
            "jobId": match["jobId"],
            "status": match["status"],
            "from": match["from"],
            "to": match["to"],
            "filesDone": int(match.get("filesDone", 0)),
            "filesTotal": int(match.get("filesTotal", 0)),
        },
    )


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    del context
    try:
        return route(event or {}, store=default_store())
    except Exception:  # noqa: BLE001 - API Gateway gets a JSON 500, not a crash
        logger.exception("request failed")
        return response(500, {"message": "internal error"})
