"""Reader Lambda (Part 1 · Collect).

SQS trigger, batch size 1. Each record body is one
:class:`gnssiw.models.SqsTicket`. This function is the parallel-ingest
operation: download, decode, tag a region, write Parquet, upsert counts.

Return value (SQS reads only ``batchItemFailures``)::

    {
      "batchItemFailures": [{"itemIdentifier": "<messageId>"}, ...],
      "processed": [{"provider", "date", "parquetKey", "counts", "profiles"}, ...]
    }

A failed record is reported in ``batchItemFailures``. SQS retries it, and
after 3 receives the message moves to the dead-letter queue. Other records
in the batch are not failed with it.

Each archive has its own Parquet key. Only atmPrf supplies DailyCounts,
since wetPf2 and BUFR can describe the same occultations.
"""

import gzip
import json
import logging
import os
import tarfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryFile
from typing import Any

from gnssiw.dates import parse_iso_date
from gnssiw.detection import expected_profiles
from gnssiw.keys import daily_counts_pk, parquet_key
from gnssiw.models import PROFILE_COLUMNS, SqsTicket
from gnssiw.regions import SEED_REGIONS, Region, region_by_id
from gnssiw.runtime import stub_mode
from gnssiw.store import finish_ingest_job
from gnssiw.ucar import PRODUCTS, archive_name, level2_prefix

logger = logging.getLogger(__name__)


def tag_profile(
    profile: dict[str, Any],
    regions: tuple[Region, ...] = SEED_REGIONS,
) -> dict[str, Any]:
    """Copy ``profile`` and set ``region_id`` to the first box that contains it.

    TODO(Collect): load custom regions from the Regions table and pass them
    in ``regions``. The first match wins; the seed boxes do not overlap.
    """
    if "lat" not in profile or "lon" not in profile:
        raise ValueError("profile needs lat and lon")
    tagged = dict(profile)
    region_id = None
    for region in regions:
        if region.bbox.contains(float(profile["lat"]), float(profile["lon"])):
            region_id = region.region_id
            break
    tagged["region_id"] = region_id
    return tagged


def aggregate_counts(
    profiles: list[dict[str, Any]],
    *,
    provider: str,
    day: str,
    include_empty: bool = False,
) -> list[dict[str, Any]]:
    """Count tagged profiles per region. Profiles outside every box are skipped."""
    totals = {}
    if include_empty:
        for region in SEED_REGIONS:
            totals[daily_counts_pk(region.region_id, provider)] = 0
    for profile in profiles:
        region_id = profile.get("region_id")
        if not region_id:
            continue
        key = daily_counts_pk(str(region_id), provider)
        totals[key] = totals.get(key, 0) + 1
    rows = []
    for key in sorted(totals):
        region_id, _provider = key.split("#", 1)
        rows.append(
            {
                "pk": key,
                "date": day,
                "count": totals[key],
                "provider": provider,
                "regionId": region_id,
            }
        )
    return rows


def with_expected(
    rows: list[dict[str, Any]],
    regions: tuple[Region, ...] = SEED_REGIONS,
) -> list[dict[str, Any]]:
    """Attach the placeholder expected count from the shared baseline helper.

    The latitude-band baseline itself is a Detect TODO
    (:func:`gnssiw.detection.expected_profiles`). Writing ``expected`` here
    keeps the DailyCounts handoff (``pk``, ``date``, ``count``, ``expected``)
    complete for Part 2.
    """
    enriched = []
    for row in rows:
        region = region_by_id(row["regionId"], regions)
        if region is None:
            raise ValueError(f"unknown region on a count row: {row['regionId']!r}")
        enriched.append(
            {
                **row,
                "expected": expected_profiles(row["provider"], region.area_km2),
            }
        )
    return enriched


def upsert_counts(
    table: dict[tuple[str, str], dict[str, Any]],
    rows: list[dict[str, Any]],
) -> None:
    """PutItem semantics. The new row replaces ``(pk, date)``; it is not added."""
    for row in rows:
        table[(row["pk"], row["date"])] = dict(row)


def archive_part(ticket: SqsTicket) -> int:
    day = parse_iso_date(ticket.date)
    prefix = level2_prefix(ticket.provider, day)
    for part, product in enumerate(PRODUCTS):
        if ticket.url == prefix + archive_name(product, day):
            return part
    raise ValueError(f"unexpected UCAR archive: {ticket.url}")


def profile_time(year, month, day, hour, minute, second):
    start = datetime(int(year), int(month), int(day), int(hour), int(minute), tzinfo=UTC)
    return start + timedelta(seconds=float(second))


def open_netcdf(data, name):
    from netCDF4 import Dataset

    if len(data) >= 128:
        return Dataset(name, memory=data)
    # UCAR writes tiny netCDF files for failed retrievals. The in-memory
    # reader rejects these, but opening the actual file exposes the bad flag.
    with NamedTemporaryFile() as file:
        file.write(data)
        file.flush()
        return Dataset(file.name)


def netcdf_profile(data, name):
    with open_netcdf(data, name) as dataset:
        quality = int(str(dataset.bad).split(",")[0])
        if quality != 0:
            return None
        # Wet profiles put a description after the nominal coordinates.
        lat = float(str(dataset.lat).split(",")[0])
        lon = float(str(dataset.lon).split(",")[0])
        if "year" in dataset.ncattrs():
            time = profile_time(
                dataset.year,
                dataset.month,
                dataset.day,
                dataset.hour,
                dataset.minute,
                dataset.second,
            )
        else:
            # CDAAC filenames contain UTC year, day of year, hour, and minute.
            stamp = ".".join(name.split(".")[1:5])
            time = datetime.strptime(stamp, "%Y.%j.%H.%M").replace(tzinfo=UTC)
        heights = dataset["MSL_alt"][:].compressed()
        lowest = min((float(height) for height in heights if -5 <= height <= 150), default=None)
    return {
        "lat": lat,
        "lon": lon,
        "time": time,
        "lowest_height_km": lowest,
        "quality": quality,
        "source_file": name,
    }


def bufr_profiles(data, name):
    import eccodes

    profiles = []
    with TemporaryFile() as file:
        file.write(data)
        file.seek(0)
        while (message := eccodes.codes_bufr_new_from_file(file)) is not None:
            try:
                eccodes.codes_set(message, "unpack", 1)
                if eccodes.codes_get(message, "numberOfSubsets") != 1:
                    raise ValueError(f"expected one BUFR profile per message in {name}")
                lat = eccodes.codes_get(message, "#1#latitude")
                lon = eccodes.codes_get(message, "#1#longitude")
                time = profile_time(
                    *(
                        eccodes.codes_get(message, key)
                        for key in ("year", "month", "day", "hour", "minute", "second")
                    )
                )
                heights = []
                for key in ("height", "geopotentialHeight"):
                    if eccodes.codes_is_defined(message, key):
                        heights.extend(eccodes.codes_get_array(message, key))
                lowest = min(
                    (float(h) / 1000 for h in heights if -5000 <= h <= 150000), default=None
                )
                quality = eccodes.codes_get(message, "radioOccultationDataQualityFlags")
                if quality == eccodes.CODES_MISSING_LONG:
                    quality = None
                profiles.append(
                    {
                        "lat": lat,
                        "lon": lon,
                        "time": time,
                        "lowest_height_km": lowest,
                        "quality": quality,
                        "source_file": name,
                    }
                )
            finally:
                eccodes.codes_release(message)
    if not profiles:
        raise ValueError(f"no BUFR message in {name}")
    return profiles


def read_archive(stream, product):
    profiles = []
    members = 0
    with gzip.GzipFile(fileobj=stream) as unzipped:
        with tarfile.open(fileobj=unzipped, mode="r|") as archive:
            for member in archive:
                name = PurePosixPath(member.name).name
                if not member.isfile() or not name.startswith(product + "_"):
                    continue
                with archive.extractfile(member) as file:
                    data = file.read()
                members += 1
                if product == "bfrPrf":
                    profiles.extend(bufr_profiles(data, name))
                else:
                    profile = netcdf_profile(data, name)
                    if profile is not None:
                        profiles.append(profile)
        # Read the gzip trailer before publishing the output.
        while unzipped.read(1024 * 1024):
            pass
    if not members:
        raise ValueError(f"no {product} profiles in archive")
    for profile in profiles:
        if not (-90 <= profile["lat"] <= 90 and -180 <= profile["lon"] <= 360):
            raise ValueError(f"bad coordinates in {profile['source_file']}")
        if profile["lon"] > 180:
            profile["lon"] -= 360
    return profiles


def decode_ticket(ticket: SqsTicket) -> list[dict[str, Any]]:
    import requests

    product = PRODUCTS[archive_part(ticket)]
    with requests.get(
        ticket.url,
        stream=True,
        timeout=(10, 60),
        allow_redirects=False,
        headers={"Accept-Encoding": "identity"},
    ) as response:
        if response.status_code != 200:
            response.raise_for_status()
            raise ValueError(f"unexpected response for {ticket.url}: {response.status_code}")
        return read_archive(response.raw, product)


def record_job_file(table, ticket):
    from botocore.exceptions import ClientError

    file_id = f"{ticket.provider}/{ticket.url.rsplit('/', 1)[-1]}"
    try:
        table.update_item(
            Key={"jobId": ticket.job_id},
            UpdateExpression="ADD filesDone :one, completedFiles :fileSet",
            ConditionExpression="attribute_exists(jobId) AND NOT contains(completedFiles, :file)",
            ExpressionAttributeValues={":one": 1, ":file": file_id, ":fileSet": {file_id}},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as error:
        code = error.response["Error"]["Code"]
        if code != "ConditionalCheckFailedException" or not error.response.get("Item"):
            raise
    finish_ingest_job(table, ticket.job_id)


def persist(ticket, profiles, counts, key):
    import boto3
    import pyarrow as pa
    import pyarrow.parquet as pq

    schema = pa.schema(
        zip(
            PROFILE_COLUMNS,
            (
                pa.float64(),
                pa.float64(),
                pa.timestamp("us", tz="UTC"),
                pa.float64(),
                pa.int64(),
                pa.string(),
                pa.string(),
            ),
            strict=True,
        )
    )
    parquet = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(profiles, schema=schema), parquet)
    boto3.client("s3").put_object(
        Bucket=os.environ["PROFILES_BUCKET"], Key=key, Body=parquet.getvalue().to_pybytes()
    )
    if counts or ticket.job_id:
        dynamodb = boto3.resource("dynamodb")
        if counts:
            table = dynamodb.Table(os.environ["DAILY_COUNTS_TABLE"])
            for row in counts:
                table.put_item(Item={**row, "expected": Decimal(str(row["expected"]))})
        if ticket.job_id:
            record_job_file(dynamodb.Table(os.environ["JOBS_TABLE"]), ticket)


def process_ticket(
    ticket: SqsTicket,
    *,
    profiles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Tag, count, and (outside stub mode) store one ticket.

    Tests pass ``profiles`` to exercise tagging without a download.
    """
    live = not stub_mode()
    part = archive_part(ticket) if live else 0
    if profiles is None:
        profiles = decode_ticket(ticket) if live else []
    tagged = [tag_profile(profile) for profile in profiles]
    counts = []
    if part == 0:
        rows = aggregate_counts(
            tagged, provider=ticket.provider, day=ticket.date, include_empty=live
        )
        counts = with_expected(rows)
    key = parquet_key(ticket.provider, ticket.date, part)
    if live:
        persist(ticket, tagged, counts, key)
    return {
        "provider": ticket.provider,
        "date": ticket.date,
        "parquetKey": key,
        "profiles": len(tagged),
        "counts": counts,
        "jobId": ticket.job_id,
    }


def handle_sqs(event: dict[str, Any]) -> dict[str, Any]:
    failures = []
    processed = []
    for record in event.get("Records") or []:
        message_id = str(record.get("messageId", ""))
        try:
            body = json.loads(record["body"])
            ticket = SqsTicket.from_message(body)
            processed.append(process_ticket(ticket))
        except Exception:  # noqa: BLE001 - SQS retries any failure, then the DLQ
            logger.exception("ticket failed: %s", message_id)
            failures.append({"itemIdentifier": message_id})
    return {"batchItemFailures": failures, "processed": processed}


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    del context
    return handle_sqs(event or {})
