"""Cross-checker Lambda (Part 3 · Alert & Show).

Second state in the daily Step Functions run. Input is the Detector output.
GPSJam fields are optional on that object; when ``gpsjamOverlap`` is absent
and the function is not in stub mode, this state downloads the day's CSV
(cached at ``gpsjam_cache_key``), matches H3 centroids to region boxes, and
fills the overlap in itself::

    {
      "date": "YYYY-MM-DD",
      "anomalies": [ ... detector rows ... ],
      "gpsjamOverlap": {"baltic": 0.42},          # fraction of cells marked high
      "correlation": {"baltic": -0.8},            # optional, region id -> r
      "streakDays": {"baltic#planetiq": 5}        # consecutive flagged days
    }

Only rows with ``flagged: true`` are scored. Output::

    {
      "date": "...",
      "results": [anomaly + gpsjamOverlap, correlation, streakDays, risk, summary, alerted],
      "notifications": [{"regionId", "regionName", "provider", "date", "risk", "summary"}],
      "mode": "stub" | "aws"
    }

A notification is produced when the risk meets the topic bar (High) and the
ongoing event is not already ``alerted``. "Already alerted" means this row,
or an earlier day of the same streak, has ``alerted: true``. Publishing uses
``sns.publish`` with message attributes ``regionId`` and ``risk``. A day that
is no longer flagged clears ``alerted`` on that row so a later event can
email again.

Writes use UpdateItem through :class:`gnssiw.store.DetectStore`, the same
rule as the Detector, so a re-run does not wipe ``count`` or ``ratio``.
Injected ``store``, ``gpsjam``, ``sns``, and ``bedrock`` run even in stub
mode; that is how the tests exercise the calls without AWS. A stub invocation
with nothing injected does not touch GPSJam, DynamoDB, SNS, or Bedrock, and
a missing overlap stays 0 (which cannot score High).
"""

import logging
import os
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from gnssiw.dates import parse_iso_date, yesterday_utc
from gnssiw.gpsjam import (
    GpsjamCache,
    default_gpsjam,
    overlap_by_region,
    paired_correlation,
    parse_gpsjam_csv,
)
from gnssiw.keys import anomaly_sk, daily_counts_pk
from gnssiw.models import Region
from gnssiw.regions import SEED_REGIONS, region_by_id
from gnssiw.risk import assign_risk, placeholder_summary, should_notify, summary_prompt
from gnssiw.runtime import bedrock_enabled, bedrock_model_id, stub_mode, trailing_window_days
from gnssiw.store import DetectStore

logger = logging.getLogger(__name__)

# The shared topic's bar. Per-subscriber ``minRisk`` / ``regionIds`` are an
# SNS filter policy set when the subscription is created.
TOPIC_MIN_RISK = "High"
ALERT_TOPIC_ENV = "ALERT_TOPIC_ARN"

_SNS: Any = None
_BEDROCK: Any = None


def _lookup(mapping: Mapping[str, Any], *keys: str, default: Any) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _regions(store: DetectStore | None) -> list[Region]:
    """Regions to match cells against. An empty table falls back to the seeds."""
    if store is None or store.regions is None:
        return list(SEED_REGIONS)
    found = store.list_regions()
    return found or list(SEED_REGIONS)


def _region_name(region_id: str, regions: Sequence[Region]) -> str:
    region = region_by_id(region_id, tuple(regions))
    if region is None:
        region = region_by_id(region_id)
    return region.name if region else region_id


def bedrock_summary(
    *,
    region_name: str,
    provider: str,
    day: str,
    ratio: float,
    overlap: float,
    risk: str,
    client: Any = None,
) -> str | None:
    """Two sentences from Bedrock, or ``None`` when the call fails or is empty.

    Any error — missing permission, throttling, a model that is not enabled
    in this region — falls back to the placeholder. The caller keeps the
    placeholder in that case.
    """
    model_id = bedrock_model_id()
    prompt = summary_prompt(
        region_name=region_name,
        provider=provider,
        day=day,
        ratio=ratio,
        overlap=overlap,
        risk=risk,
    )
    try:
        runtime = client if client is not None else _bedrock_client()
        response = runtime.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 200, "temperature": 0},
        )
        parts = response.get("output", {}).get("message", {}).get("content") or []
        text = "".join(part.get("text", "") for part in parts if isinstance(part, dict)).strip()
    except Exception:
        logger.exception("Bedrock summary failed for %s; using the placeholder", region_name)
        return None
    if not text:
        logger.info("Bedrock returned an empty summary for %s", region_name)
        return None
    return text


def _bedrock_client() -> Any:
    global _BEDROCK
    if _BEDROCK is None:
        import boto3

        _BEDROCK = boto3.client("bedrock-runtime")
    return _BEDROCK


def enrich(
    anomaly: Mapping[str, Any],
    *,
    overlap: float,
    correlation: float | None,
    streak_days: int,
    region_name: str,
    bedrock: Any = None,
) -> dict[str, Any]:
    """Add the Part 3 fields to one flagged anomaly."""
    risk = assign_risk(
        ratio=float(anomaly["ratio"]),
        z_score=None if anomaly.get("z") is None else float(anomaly["z"]),
        gpsjam_overlap=float(overlap),
        streak_days=streak_days,
    )
    summary = placeholder_summary(
        region_name=region_name,
        ratio=float(anomaly["ratio"]),
        overlap=float(overlap),
        risk=risk,
    )
    if bedrock_enabled() and risk == "High":
        rewritten = bedrock_summary(
            region_name=region_name,
            provider=str(anomaly["provider"]),
            day=str(anomaly["date"]),
            ratio=float(anomaly["ratio"]),
            overlap=float(overlap),
            risk=risk,
            client=bedrock,
        )
        if rewritten:
            summary = rewritten
    # Low clears the flag so the next separate event can alert. Anything else
    # keeps a flag that was already set, and sets it when we are about to send.
    if risk == "Low":
        alerted = False
        notify = False
    else:
        alerted = bool(anomaly.get("alerted"))
        notify = should_notify(risk=risk, min_risk=TOPIC_MIN_RISK, already_alerted=alerted)
        alerted = True if notify else alerted
    enriched = {
        **anomaly,
        "sk": anomaly_sk(str(anomaly["regionId"]), str(anomaly["provider"])),
        "gpsjamOverlap": float(overlap),
        "correlation": correlation,
        "streakDays": streak_days,
        "risk": risk,
        "summary": summary,
        "alerted": alerted,
    }
    notification = None
    if notify:
        notification = {
            "regionId": anomaly["regionId"],
            "regionName": region_name,
            "provider": anomaly["provider"],
            "date": anomaly["date"],
            "risk": risk,
            "summary": summary,
        }
    return {"row": enriched, "notification": notification}


def already_alerted(
    store: DetectStore | None,
    *,
    day: date,
    sk: str,
    streak_days: int,
    hinted: bool,
) -> bool:
    """True when this ongoing streak has already produced an email.

    ``hinted`` is the flag carried on the event (a re-run that passes the
    previous results back). The table is the source of truth for a Step
    Functions re-run, which receives the Detector output and not the previous
    Cross-checker row: today's item, and each earlier day of the streak.
    """
    if hinted:
        return True
    if store is None or store.anomalies is None or streak_days < 1:
        return False
    for offset in range(streak_days):
        prior = (day - timedelta(days=offset)).isoformat()
        row = store.get_anomaly(prior, sk)
        if row and row.get("alerted"):
            return True
    return False


def clear_alerted(store: DetectStore, day: str, sk: str) -> bool:
    """Set ``alerted`` false on an existing row that has gone back to Low.

    Does not create a row for a quiet day that was never stored. Returns
    whether a flag was cleared.
    """
    if store.anomalies is None:
        return False
    existing = store.get_anomaly(day, sk)
    if not existing or not existing.get("alerted"):
        return False
    store.upsert_anomaly(
        {
            "date": day,
            "sk": sk,
            "alerted": False,
            "risk": "Low",
            "flagged": False,
        }
    )
    return True


def persist_result(store: DetectStore, row: Mapping[str, Any]) -> None:
    """UpdateItem the Alert & Show attributes. Detect's count and ratio stay."""
    if store.anomalies is None:
        return
    store.upsert_anomaly(
        {
            "date": str(row["date"]),
            "sk": str(row["sk"]),
            "regionId": str(row["regionId"]),
            "provider": str(row["provider"]),
            "gpsjamOverlap": float(row["gpsjamOverlap"]),
            "correlation": row.get("correlation"),
            "streakDays": int(row["streakDays"]),
            "risk": str(row["risk"]),
            "summary": str(row["summary"]),
            "alerted": bool(row["alerted"]),
            "flagged": bool(row.get("flagged", True)),
        }
    )


def publish_alerts(sns: Any, topic_arn: str, notifications: Sequence[Mapping[str, Any]]) -> int:
    """Publish one SNS message per notification. Attributes drive the filter policy."""
    if not topic_arn:
        raise RuntimeError(f"{ALERT_TOPIC_ENV} is not configured")
    sent = 0
    for note in notifications:
        region_id = str(note["regionId"])
        risk = str(note["risk"])
        subject = f"GNSS interference {risk}: {note.get('regionName', region_id)}"
        sns.publish(
            TopicArn=topic_arn,
            Subject=subject[:100],
            Message=str(note["summary"]),
            MessageAttributes={
                "regionId": {"DataType": "String", "StringValue": region_id},
                "risk": {"DataType": "String", "StringValue": risk},
            },
        )
        sent += 1
    return sent


def sns_client() -> Any:
    """Cached ``boto3.client('sns')``. Imported here so tests do not need boto3."""
    global _SNS
    if _SNS is None:
        import boto3

        _SNS = boto3.client("sns")
    return _SNS


def load_overlaps(source: GpsjamCache, day: date, regions: Sequence[Region]) -> dict[str, float]:
    """Download (or read the cache) and match cells to ``regions``."""
    text = source.csv_text(day)
    rows = parse_gpsjam_csv(text)
    overlaps = overlap_by_region(rows, regions)
    logger.info(
        "GPSJam %s: %s cells, %s regions",
        day.isoformat(),
        len(rows),
        len(overlaps),
    )
    return overlaps


def correlation_by_series(
    store: DetectStore,
    source: GpsjamCache,
    *,
    day: date,
    window_days: int,
    regions: Sequence[Region],
    series: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], float | None]:
    """Pearson of each region/provider's ratios against cached GPSJam overlap.

    Only days already in the cache are paired. History is not downloaded: the
    daily run fills one CSV, and correlation appears once three cached days
    line up with scored ratios. Today's file is included when this run just
    cached it.
    """
    if store.daily_counts is None:
        return {}
    start = (day - timedelta(days=window_days)).isoformat()
    end = day.isoformat()
    cached_overlap: dict[str, dict[str, float]] = {}
    cursor = parse_iso_date(start)
    while cursor <= day:
        text = source.get_cached(cursor)
        if text is not None:
            cached_overlap[cursor.isoformat()] = overlap_by_region(parse_gpsjam_csv(text), regions)
        cursor += timedelta(days=1)

    found: dict[tuple[str, str], float | None] = {}
    for region_id, provider in series:
        rows = store.query_counts(daily_counts_pk(region_id, provider), start, end)
        ratios: list[float] = []
        overlaps: list[float] = []
        for row in rows:
            stored_day = str(row.get("date", ""))
            if row.get("ratio") is None or stored_day not in cached_overlap:
                continue
            ratios.append(float(row["ratio"]))
            overlaps.append(float(cached_overlap[stored_day].get(region_id, 0.0)))
        found[(region_id, provider)] = paired_correlation(ratios, overlaps)
    return found


def default_store() -> DetectStore | None:
    """The configured tables, or ``None`` in stub mode / without the env vars."""
    if stub_mode():
        return None
    return DetectStore.from_env()


def run(
    event: dict[str, Any] | None,
    *,
    store: DetectStore | None = None,
    gpsjam: GpsjamCache | None = None,
    sns: Any = None,
    bedrock: Any = None,
) -> dict[str, Any]:
    payload = event or {}
    day = parse_iso_date(payload["date"]) if payload.get("date") else yesterday_utc()
    anomalies = payload.get("anomalies") or []
    if not isinstance(anomalies, list):
        raise ValueError("anomalies must be a list")

    active = default_store() if store is None else store
    source = gpsjam
    if source is None and not stub_mode() and not payload.get("gpsjamOverlap"):
        source = default_gpsjam()
    regions = _regions(active)

    if payload.get("gpsjamOverlap"):
        overlaps = dict(payload["gpsjamOverlap"])
    elif source is not None:
        overlaps = load_overlaps(source, day, regions)
    else:
        logger.info("GPSJam not loaded for %s; overlap defaults to 0", day.isoformat())
        overlaps = {}
    correlations = dict(payload.get("correlation") or {})
    streaks = payload.get("streakDays") or {}

    flagged_keys = [
        (str(anomaly["regionId"]), str(anomaly["provider"]))
        for anomaly in anomalies
        if isinstance(anomaly, dict) and anomaly.get("flagged")
    ]
    computed: dict[tuple[str, str], float | None] = {}
    if source is not None and active is not None and active.daily_counts is not None:
        computed = correlation_by_series(
            active,
            source,
            day=day,
            window_days=trailing_window_days(),
            regions=regions,
            series=flagged_keys,
        )

    results = []
    notifications = []
    for anomaly in anomalies:
        if not isinstance(anomaly, dict):
            raise ValueError("each anomaly must be an object")
        region_id = str(anomaly["regionId"])
        provider = str(anomaly["provider"])
        sk = anomaly_sk(region_id, provider)
        if not anomaly.get("flagged"):
            if active is not None:
                clear_alerted(active, day.isoformat(), sk)
            continue
        streak = int(_lookup(streaks, sk, region_id, default=int(anomaly.get("streakDays", 1))))
        overlap = float(_lookup(overlaps, region_id, default=0.0))
        if region_id in correlations and correlations[region_id] is not None:
            correlation: float | None = float(correlations[region_id])
        else:
            correlation = computed.get((region_id, provider))
        prepared = dict(anomaly)
        prepared["alerted"] = already_alerted(
            active,
            day=day,
            sk=sk,
            streak_days=streak,
            hinted=bool(anomaly.get("alerted")),
        )
        scored = enrich(
            prepared,
            overlap=overlap,
            correlation=correlation,
            streak_days=streak,
            region_name=_region_name(region_id, regions),
            bedrock=bedrock,
        )
        results.append(scored["row"])
        if active is not None:
            persist_result(active, scored["row"])
        if scored["notification"] is not None:
            notifications.append(scored["notification"])

    publisher = sns
    if publisher is None and notifications and not stub_mode():
        publisher = sns_client()
    if notifications and publisher is not None:
        topic = os.environ.get(ALERT_TOPIC_ENV, "")
        sent = publish_alerts(publisher, topic, notifications)
        logger.info("published %s alert(s) for %s", sent, day.isoformat())
    return {
        "date": day.isoformat(),
        "results": results,
        "notifications": notifications,
        "mode": "stub" if stub_mode() else "aws",
    }


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    del context
    return run(event)
