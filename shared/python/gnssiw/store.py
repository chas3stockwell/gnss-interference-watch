"""DynamoDB access for the tables the Lambdas share.

One class, :class:`DetectStore`, wraps Regions, DailyCounts, Anomalies, Jobs,
and Subscriptions. Detect built it; Alert & Show uses the same Anomalies
writes (UpdateItem, so ``alerted`` survives a Detector re-run) and adds the
Subscriptions table. Keys and attribute names are ``docs/dynamodb-schema.md``.

Two rules shape this module:

* **boto3 is imported lazily.** Only :func:`dynamodb_resource` imports it, so
  the unit tests and every pure helper run without boto3 installed, which is
  what CI has. The Lambda runtime provides it.
* **Expressions are written as strings, not ``boto3.dynamodb.conditions``.**
  Nothing here needs boto3 at import time, and ``tests/fakes.py`` can stand in
  for a real table.

Numbers go in as :class:`decimal.Decimal` (DynamoDB rejects ``float``) and come
back out as ``int`` or ``float`` through :func:`from_dynamo`.
"""

import os
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from gnssiw.models import BoundingBox, Region
from gnssiw.regions import SEED_REGIONS, approximate_area_km2

REGIONS_TABLE_ENV = "REGIONS_TABLE"
DAILY_COUNTS_TABLE_ENV = "DAILY_COUNTS_TABLE"
ANOMALIES_TABLE_ENV = "ANOMALIES_TABLE"
JOBS_TABLE_ENV = "JOBS_TABLE"
SUBSCRIPTIONS_TABLE_ENV = "SUBSCRIPTIONS_TABLE"

# Jobs that still own queue traffic, so a new overlapping range is a 409.
OPEN_JOB_STATUSES: tuple[str, ...] = ("queued", "running")

_RESOURCE: Any = None


def finish_ingest_job(table, job_id):
    from botocore.exceptions import ClientError

    try:
        table.update_item(
            Key={"jobId": job_id},
            UpdateExpression="SET #status = :done",
            ConditionExpression=(
                "#status = :running AND attribute_exists(plannedDays) "
                "AND size(plannedDays) = #days AND filesDone = filesTotal"
            ),
            ExpressionAttributeNames={"#status": "status", "#days": "days"},
            ExpressionAttributeValues={":running": "running", ":done": "done"},
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def dynamodb_resource() -> Any:
    """Cached ``boto3.resource("dynamodb")``. The only boto3 import here."""
    global _RESOURCE
    if _RESOURCE is None:
        import boto3  # Lambda provides it; CI does not install it.

        _RESOURCE = boto3.resource("dynamodb")
    return _RESOURCE


def to_dynamo(value: Any) -> Any:
    """Convert floats to ``Decimal`` recursively, leaving everything else."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        # str() first: Decimal(0.1) would store the binary rounding error.
        return Decimal(str(value))
    if isinstance(value, Mapping):
        return {key: to_dynamo(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [to_dynamo(item) for item in value]
    return value


def from_dynamo(value: Any) -> Any:
    """Convert ``Decimal`` back to ``int`` or ``float`` recursively."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, Decimal):
        as_int = int(value)
        return as_int if value == as_int else float(value)
    if isinstance(value, Mapping):
        return {key: from_dynamo(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [from_dynamo(item) for item in value]
    return value


def region_to_item(region: Region) -> dict[str, Any]:
    """Regions row for one region. Attribute names match the API shape."""
    return to_dynamo(
        {
            "regionId": region.region_id,
            "name": region.name,
            "minLat": region.bbox.min_lat,
            "maxLat": region.bbox.max_lat,
            "minLon": region.bbox.min_lon,
            "maxLon": region.bbox.max_lon,
            "type": region.type,
            "areaKm2": region.area_km2,
        }
    )


def region_from_item(item: Mapping[str, Any]) -> Region:
    """Rebuild a :class:`~gnssiw.models.Region` from a Regions row."""
    plain = from_dynamo(dict(item))
    try:
        box = BoundingBox(
            min_lat=float(plain["minLat"]),
            max_lat=float(plain["maxLat"]),
            min_lon=float(plain["minLon"]),
            max_lon=float(plain["maxLon"]),
        )
        region_id = str(plain["regionId"])
        name = str(plain["name"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"bad Regions row: {item!r}") from exc
    area = plain.get("areaKm2")
    return Region(
        region_id=region_id,
        name=name,
        bbox=box,
        type=str(plain.get("type", "custom")),
        # A hand-written row may omit the area; recompute instead of failing.
        area_km2=float(area) if area else approximate_area_km2(box),
    )


def seed_order(regions: Iterable[Region]) -> list[Region]:
    """Seed regions first, in catalogue order, then custom ones by id.

    The Reader tags a profile with the *first* box that contains it, so this
    order is also the tie-break when a custom box overlaps a seed box: the
    seed region keeps the profile.
    """
    seed_ids = [region.region_id for region in SEED_REGIONS]
    by_id = {region.region_id: region for region in regions}
    ordered = [by_id.pop(region_id) for region_id in seed_ids if region_id in by_id]
    ordered.extend(by_id[region_id] for region_id in sorted(by_id))
    return ordered


class DetectStore:
    """Thin typed wrapper over the four tables. Tables may be ``None``.

    A missing table raises :class:`RuntimeError` on first use rather than at
    construction, so a function with only some of the environment variables
    still works for the calls it can make.
    """

    def __init__(
        self,
        *,
        regions: Any = None,
        daily_counts: Any = None,
        anomalies: Any = None,
        jobs: Any = None,
        subscriptions: Any = None,
    ) -> None:
        self.regions = regions
        self.daily_counts = daily_counts
        self.anomalies = anomalies
        self.jobs = jobs
        self.subscriptions = subscriptions

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "DetectStore | None":
        """Build a store from the table-name environment variables.

        Returns ``None`` when none of them is set, which is how a local
        invocation without the SAM environment stays off AWS.
        """
        environ = os.environ if env is None else env
        names = {
            "regions": environ.get(REGIONS_TABLE_ENV, ""),
            "daily_counts": environ.get(DAILY_COUNTS_TABLE_ENV, ""),
            "anomalies": environ.get(ANOMALIES_TABLE_ENV, ""),
            "jobs": environ.get(JOBS_TABLE_ENV, ""),
            "subscriptions": environ.get(SUBSCRIPTIONS_TABLE_ENV, ""),
        }
        if not any(names.values()):
            return None
        resource = dynamodb_resource()
        return cls(**{key: resource.Table(name) if name else None for key, name in names.items()})

    def _table(self, attribute: str, env_name: str) -> Any:
        table = getattr(self, attribute)
        if table is None:
            raise RuntimeError(f"{env_name} is not configured")
        return table

    # --- Regions ---------------------------------------------------------

    def list_regions(self) -> list[Region]:
        """Scan Regions. Four to a few dozen rows, so a Scan is the cheap read."""
        table = self._table("regions", REGIONS_TABLE_ENV)
        items: list[Mapping[str, Any]] = []
        kwargs: dict[str, Any] = {}
        while True:
            page = table.scan(**kwargs)
            items.extend(page.get("Items") or [])
            start_key = page.get("LastEvaluatedKey")
            if not start_key:
                break
            kwargs["ExclusiveStartKey"] = start_key
        return seed_order(region_from_item(item) for item in items)

    def get_region(self, region_id: str) -> Region | None:
        table = self._table("regions", REGIONS_TABLE_ENV)
        item = table.get_item(Key={"regionId": region_id}).get("Item")
        return None if item is None else region_from_item(item)

    def put_region(self, region: Region) -> None:
        table = self._table("regions", REGIONS_TABLE_ENV)
        table.put_item(Item=region_to_item(region))

    # --- DailyCounts -----------------------------------------------------

    def query_counts(self, pk: str, start: str, end: str) -> list[dict[str, Any]]:
        """Rows for one ``region#provider`` between two dates, oldest first.

        ``date`` is a DynamoDB reserved word, hence the ``#date`` placeholder.
        """
        table = self._table("daily_counts", DAILY_COUNTS_TABLE_ENV)
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "pk = :pk AND #date BETWEEN :start AND :end",
            "ExpressionAttributeNames": {"#date": "date"},
            "ExpressionAttributeValues": {":pk": pk, ":start": start, ":end": end},
        }
        items: list[Mapping[str, Any]] = []
        while True:
            page = table.query(**kwargs)
            items.extend(page.get("Items") or [])
            start_key = page.get("LastEvaluatedKey")
            if not start_key:
                break
            kwargs["ExclusiveStartKey"] = start_key
        rows = [from_dynamo(dict(item)) for item in items]
        return sorted(rows, key=lambda row: str(row.get("date", "")))

    def save_scores(
        self,
        pk: str,
        day: str,
        *,
        expected: float,
        ratio: float,
        z_score: float | None,
    ) -> None:
        """Write Detect's three attributes back onto a DailyCounts row.

        UpdateItem, not PutItem: Collect owns ``count`` on this item and must
        not lose it. ``expected``, ``ratio``, and ``z`` are reserved words or
        close enough to warrant placeholders.
        """
        table = self._table("daily_counts", DAILY_COUNTS_TABLE_ENV)
        table.update_item(
            Key={"pk": pk, "date": day},
            UpdateExpression="SET #expected = :expected, #ratio = :ratio, #z = :z",
            ExpressionAttributeNames={
                "#expected": "expected",
                "#ratio": "ratio",
                "#z": "z",
            },
            ExpressionAttributeValues=to_dynamo(
                {":expected": expected, ":ratio": ratio, ":z": z_score}
            ),
        )

    # --- Anomalies -------------------------------------------------------

    def upsert_anomaly(self, item: Mapping[str, Any]) -> None:
        """Write the Detect-owned attributes of one Anomalies row.

        UpdateItem rather than the PutItem in the contract doc, and on purpose:
        Alert & Show stores ``risk``, ``summary``, and ``alerted`` on this same
        item. A PutItem would wipe ``alerted`` if the Detector re-ran after the
        Cross-checker, and the next run would email the same event twice.
        """
        table = self._table("anomalies", ANOMALIES_TABLE_ENV)
        fields = {key: value for key, value in item.items() if key not in ("date", "sk")}
        if not fields:
            raise ValueError("anomaly needs at least one attribute besides its key")
        names = {f"#{key}": key for key in fields}
        values = {f":{key}": value for key, value in fields.items()}
        assignments = ", ".join(f"#{key} = :{key}" for key in fields)
        table.update_item(
            Key={"date": item["date"], "sk": item["sk"]},
            UpdateExpression=f"SET {assignments}",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=to_dynamo(values),
        )

    def get_anomaly(self, day: str, sk: str) -> dict[str, Any] | None:
        """One Anomalies row, or ``None`` when that day and region were not stored."""
        table = self._table("anomalies", ANOMALIES_TABLE_ENV)
        item = table.get_item(Key={"date": day, "sk": sk}).get("Item")
        return None if item is None else from_dynamo(dict(item))

    def query_anomalies(self, day: str) -> list[dict[str, Any]]:
        """Every anomaly row stored for one day, sort key ascending."""
        table = self._table("anomalies", ANOMALIES_TABLE_ENV)
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "#date = :date",
            "ExpressionAttributeNames": {"#date": "date"},
            "ExpressionAttributeValues": {":date": day},
        }
        items: list[Mapping[str, Any]] = []
        while True:
            page = table.query(**kwargs)
            items.extend(page.get("Items") or [])
            start_key = page.get("LastEvaluatedKey")
            if not start_key:
                break
            kwargs["ExclusiveStartKey"] = start_key
        rows = [from_dynamo(dict(item)) for item in items]
        return sorted(rows, key=lambda row: str(row.get("sk", "")))

    # --- Subscriptions ---------------------------------------------------

    def put_subscription(self, item: Mapping[str, Any]) -> None:
        """Write one Subscriptions row. PutItem: the id is new, so nothing is merged."""
        table = self._table("subscriptions", SUBSCRIPTIONS_TABLE_ENV)
        table.put_item(Item=to_dynamo(dict(item)))

    # --- Jobs ------------------------------------------------------------

    def put_job(self, job: Mapping[str, Any]) -> None:
        table = self._table("jobs", JOBS_TABLE_ENV)
        table.put_item(Item=to_dynamo(dict(job)))

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        table = self._table("jobs", JOBS_TABLE_ENV)
        item = table.get_item(Key={"jobId": job_id}).get("Item")
        return None if item is None else from_dynamo(dict(item))

    def open_jobs(self, statuses: Sequence[str] = OPEN_JOB_STATUSES) -> list[dict[str, Any]]:
        """Queued or running jobs. One row per backfill, so a Scan is fine."""
        table = self._table("jobs", JOBS_TABLE_ENV)
        placeholders = {f":status{index}": status for index, status in enumerate(statuses)}
        kwargs: dict[str, Any] = {
            "FilterExpression": f"#status IN ({', '.join(placeholders)})",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": dict(placeholders),
        }
        items: list[Mapping[str, Any]] = []
        while True:
            page = table.scan(**kwargs)
            items.extend(page.get("Items") or [])
            start_key = page.get("LastEvaluatedKey")
            if not start_key:
                break
            kwargs["ExclusiveStartKey"] = start_key
        return [from_dynamo(dict(item)) for item in items]

    def update_job(self, job_id: str, **fields: Any) -> None:
        """SET the given attributes on one job row."""
        if not fields:
            raise ValueError("update_job needs at least one field")
        table = self._table("jobs", JOBS_TABLE_ENV)
        names = {f"#{key}": key for key in fields}
        values = {f":{key}": value for key, value in fields.items()}
        assignments = ", ".join(f"#{key} = :{key}" for key in fields)
        table.update_item(
            Key={"jobId": job_id},
            UpdateExpression=f"SET {assignments}",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=to_dynamo(values),
        )
