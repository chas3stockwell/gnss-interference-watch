"""Planner Lambda (Part 1 · Collect).

EventBridge calls this once a day. ``POST /analyses`` calls it once per date
when someone asks for a backfill, passing ``jobId`` so the Reader can update
that job's progress.

Input (every field optional)::

    {
      "date": "YYYY-MM-DD",             # default: yesterday UTC
      "providers": ["planetiq", "spire", "cosmic2"],
      "jobId": "..."                    # present on a backfill
    }

Output::

    {
      "date": "YYYY-MM-DD",
      "tickets": [{"provider", "date", "url", "jobId"?}, ...],
      "enqueued": <int>,
      "mode": "stub" | "sqs"
    }

The stub returns provider directories. Live mode sends one SQS ticket
for each published atmPrf, wetPf2, or bfrPrf archive.
"""

import json
import logging
import os
from typing import Any

from gnssiw.dates import parse_iso_date, yesterday_utc
from gnssiw.models import PROVIDERS, SqsTicket
from gnssiw.runtime import stub_mode
from gnssiw.store import dynamodb_resource, finish_ingest_job
from gnssiw.ucar import list_archives, placeholder_tickets

logger = logging.getLogger(__name__)


def resolve_providers(event: dict[str, Any]) -> list[str]:
    requested = event.get("providers") or list(PROVIDERS)
    if not isinstance(requested, list) or not requested:
        raise ValueError("providers must be a non-empty list")
    unknown = [provider for provider in requested if provider not in PROVIDERS]
    if unknown:
        raise ValueError(f"unknown providers: {unknown}")
    return list(dict.fromkeys(requested))


def build_plan(event: dict[str, Any] | None) -> dict[str, Any]:
    payload = event or {}
    if payload.get("date"):
        day = parse_iso_date(payload["date"])
    else:
        day = yesterday_utc()
    providers = resolve_providers(payload)
    job_id = payload.get("jobId")
    if job_id is not None and not isinstance(job_id, str):
        raise ValueError("jobId must be a string")
    if stub_mode():
        tickets = placeholder_tickets(day, providers, job_id=job_id)
    else:
        tickets = []
        for provider in providers:
            for url in list_archives(provider, day):
                tickets.append(SqsTicket(provider, day.isoformat(), url, job_id))
    return {
        "date": day.isoformat(),
        "providers": providers,
        "jobId": job_id,
        "tickets": [ticket.to_message() for ticket in tickets],
    }


def enqueue(tickets: list[dict[str, str]]) -> int:
    import boto3

    queue_url = os.environ["QUEUE_URL"]
    sqs = boto3.client("sqs")
    for ticket in tickets:
        sqs.send_message(QueueUrl=queue_url, MessageBody=json.dumps(ticket))
    return len(tickets)


def record_job_plan(job_id, day, count):
    from botocore.exceptions import ClientError

    table = dynamodb_resource().Table(os.environ["JOBS_TABLE"])
    try:
        table.update_item(
            Key={"jobId": job_id},
            UpdateExpression="SET #status = :running ADD filesTotal :count, plannedDays :daySet",
            ConditionExpression=(
                "#status IN (:queued, :running) AND NOT contains(plannedDays, :day)"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":running": "running",
                ":queued": "queued",
                ":count": count,
                ":day": day,
                ":daySet": {day},
            },
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as error:
        if error.response["Error"][
            "Code"
        ] != "ConditionalCheckFailedException" or not error.response.get("Item"):
            raise
    finish_ingest_job(table, job_id)


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    del context  # Lambda supplies this; the stub does not use it.
    plan = build_plan(event)
    if stub_mode():
        logger.info("stub planner: %s tickets for %s", len(plan["tickets"]), plan["date"])
        plan["enqueued"] = 0
        plan["mode"] = "stub"
        return plan
    plan["enqueued"] = enqueue(plan["tickets"])
    if plan["jobId"]:
        record_job_plan(plan["jobId"], plan["date"], plan["enqueued"])
    plan["mode"] = "sqs"
    return plan
