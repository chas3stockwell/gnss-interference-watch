"""Alert API Lambda (Part 3 · Alert & Show). API Gateway REST proxy.

Routes:

* ``GET /hotspots?date=YYYY-MM-DD`` — flagged regions for that UTC day.
  ``date`` defaults to yesterday, which is the latest closed day. Rows come
  from the Anomalies table (partition key ``date``) once a store is configured
  or injected. Stub mode with no store returns an empty list.
* ``POST /subscriptions`` — ``{email, regionIds?, minRisk?}``. The row is
  written to Subscriptions and ``sns.subscribe`` (protocol email) is called
  with a filter policy on ``regionId`` and ``risk``. ``confirmed`` stays false:
  SNS emails the confirmation link, and this service has no webhook that
  watches the click. The returned subscription ARN is stored anyway
  (``PendingConfirmation`` until they accept).

Status codes match ``docs/openapi.yaml``. ``hotspots=`` still overrides the
query, which is how the original tests pin a response. Injected ``store`` and
``sns`` run even in stub mode.
"""

import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from gnssiw.dates import parse_iso_date, yesterday_utc
from gnssiw.models import RISK_LEVELS
from gnssiw.regions import SEED_REGIONS, region_by_id
from gnssiw.responses import BodyError, parse_body, query_params, response
from gnssiw.runtime import stub_mode
from gnssiw.store import DetectStore

logger = logging.getLogger(__name__)

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ALERT_TOPIC_ENV = "ALERT_TOPIC_ARN"
_HOTSPOT_FIELDS = (
    "date",
    "regionId",
    "provider",
    "ratio",
    "z",
    "gpsjamOverlap",
    "correlation",
    "risk",
    "summary",
)

_SNS: Any = None


def subscription_filter(region_ids: list[str], min_risk: str) -> dict[str, list[str]]:
    """SNS filter policy body. A Baltic/High subscriber does not get the Black Sea.

    Attributes are OR within a key and AND across keys. ``minRisk`` of Medium
    allows Medium and High; the Cross-checker itself only publishes High, so
    a lower bar is ready for a later change without emailing below it.
    """
    if min_risk not in RISK_LEVELS:
        raise ValueError(f"unknown minRisk: {min_risk!r}")
    start = RISK_LEVELS.index(min_risk)
    return {"regionId": list(region_ids), "risk": list(RISK_LEVELS[start:])}


def subscribe_email(
    sns: Any,
    *,
    topic_arn: str,
    email: str,
    region_ids: list[str],
    min_risk: str,
) -> str:
    """Create the email subscription and return the ARN SNS handed back."""
    if not topic_arn:
        raise RuntimeError(f"{ALERT_TOPIC_ENV} is not configured")
    policy = subscription_filter(region_ids, min_risk)
    result = sns.subscribe(
        TopicArn=topic_arn,
        Protocol="email",
        Endpoint=email,
        ReturnSubscriptionArn=True,
        Attributes={
            "FilterPolicy": json.dumps(policy),
            "FilterPolicyScope": "MessageAttributes",
        },
    )
    return str(result.get("SubscriptionArn") or "")


def sns_client() -> Any:
    global _SNS
    if _SNS is None:
        import boto3

        _SNS = boto3.client("sns")
    return _SNS


def _known_region(region_id: str, store: DetectStore | None) -> bool:
    """Seed boxes always count. A custom id counts when the Regions table has it."""
    if region_by_id(region_id) is not None:
        return True
    if store is None or store.regions is None:
        return False
    return store.get_region(region_id) is not None


def default_store() -> DetectStore | None:
    """The configured tables, or ``None`` in stub mode / without the env vars."""
    if stub_mode():
        return None
    return DetectStore.from_env()


def to_hotspot(row: dict[str, Any]) -> dict[str, Any]:
    """The OpenAPI hotspot object, from one Anomalies item."""
    hotspot: dict[str, Any] = {}
    for field in _HOTSPOT_FIELDS:
        if field in row:
            hotspot[field] = row[field]
    hotspot.setdefault("gpsjamOverlap", 0.0)
    if "z" not in hotspot:
        hotspot["z"] = None
    return hotspot


def route(
    event: dict[str, Any],
    *,
    hotspots: list[dict[str, Any]] | None = None,
    store: DetectStore | None = None,
    sns: Any = None,
) -> dict[str, Any]:
    """``hotspots`` lets tests supply the rows a DynamoDB query would return."""
    method = str(event.get("httpMethod") or "").upper()
    resource = str(event.get("resource") or event.get("path") or "")
    active = store if store is not None else default_store()
    try:
        if method == "GET" and resource == "/hotspots":
            return _get_hotspots(event, hotspots, active)
        if method == "POST" and resource == "/subscriptions":
            return _post_subscription(event, active, sns)
    except BodyError as exc:
        return response(400, {"message": str(exc)})
    return response(404, {"message": "not found"})


def _get_hotspots(
    event: dict[str, Any],
    hotspots: list[dict[str, Any]] | None,
    store: DetectStore | None,
) -> dict[str, Any]:
    query = query_params(event)
    if "date" in query and query["date"]:
        try:
            day = parse_iso_date(query["date"])
        except ValueError as exc:
            raise BodyError(str(exc)) from exc
    else:
        day = yesterday_utc()
    if hotspots is not None:
        rows = list(hotspots)
    elif store is not None and store.anomalies is not None:
        stored = store.query_anomalies(day.isoformat())
        rows = [to_hotspot(row) for row in stored if row.get("flagged")]
    else:
        rows = []
    rows.sort(key=lambda row: (str(row.get("regionId", "")), str(row.get("provider", ""))))
    return response(200, {"date": day.isoformat(), "hotspots": rows})


def _post_subscription(
    event: dict[str, Any],
    store: DetectStore | None,
    sns: Any,
) -> dict[str, Any]:
    body = parse_body(event)
    email = body.get("email")
    if not isinstance(email, str) or _EMAIL.fullmatch(email.strip()) is None:
        raise BodyError("email is invalid")
    min_risk = body.get("minRisk", "High")
    if min_risk not in RISK_LEVELS:
        raise BodyError("minRisk must be Low, Medium, or High")
    if "regionIds" in body and body["regionIds"] is not None:
        region_ids = body["regionIds"]
        if not isinstance(region_ids, list) or not region_ids:
            raise BodyError("regionIds must be a non-empty list")
        unknown = [
            region_id
            for region_id in region_ids
            if not isinstance(region_id, str) or not _known_region(region_id, store)
        ]
        if unknown:
            raise BodyError(f"unknown regions: {unknown}")
        chosen = list(region_ids)
    else:
        chosen = [region.region_id for region in SEED_REGIONS]
    created: dict[str, Any] = {
        "subscriptionId": f"sub-{uuid.uuid4().hex[:12]}",
        "email": email.strip(),
        "regionIds": chosen,
        "minRisk": min_risk,
        "confirmed": False,
        "created": datetime.now(UTC).replace(microsecond=0).isoformat(),
    }
    client = sns
    if client is None and not stub_mode():
        client = sns_client()
    if client is not None:
        arn = subscribe_email(
            client,
            topic_arn=os.environ.get(ALERT_TOPIC_ENV, ""),
            email=created["email"],
            region_ids=chosen,
            min_risk=min_risk,
        )
        if arn:
            created["snsSubscriptionArn"] = arn
        logger.info("subscribed %s (%s)", created["subscriptionId"], created["email"])
    if store is not None and store.subscriptions is not None:
        store.put_subscription(created)
    return response(201, created)


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    del context
    try:
        return route(event or {})
    except Exception:  # noqa: BLE001 - API Gateway gets a JSON 500, not a crash
        logger.exception("request failed")
        return response(500, {"message": "internal error"})
