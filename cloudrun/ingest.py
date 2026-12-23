"""Daily Cloud Run job: UCAR ``bfrPrf`` + GPSJam → compact live counts.

Downloads one archive at a time, writes DailyCounts JSON, deletes the raw
archive, and skips a day that is already complete. The first run backfills a
short recent window so the demo is not empty.

Environment:

* ``LIVE_COUNTS_BUCKET`` or ``LIVE_COUNTS_DIR`` — durable compact store
* ``BACKFILL_DAYS`` — how many available days to fill (default 14)
* ``FORCE_RELOAD`` — ``1`` re-downloads a day that is already stored
* ``INGEST_DATE`` — optional single ``YYYY-MM-DD`` instead of the window
"""

from __future__ import annotations

import json
import logging
import os
import resource
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from cloudrun.bufr_counts import LIVE_PRODUCT, SOURCE_LIVE, counts_from_archive
from cloudrun.live_store import LiveCountsStore, open_live_store
from gnssiw.dates import parse_iso_date, yesterday_utc
from gnssiw.gpsjam import daily_csv_url, http_get_text, overlap_by_region, parse_gpsjam_csv
from gnssiw.models import PROVIDERS
from gnssiw.regions import SEED_REGIONS
from gnssiw.ucar import DirectoryLinks, archive_name, level2_prefix

logger = logging.getLogger(__name__)

USER_AGENT = "gnss-interference-watch/0.1 (educational; daily Cloud Run demo pull)"
DEFAULT_BACKFILL_DAYS = 14
LOOKBACK_LIMIT_DAYS = 28
PAUSE_SECONDS = 1.0
DOWNLOAD_TIMEOUT = (10, 300)
RETRY_WAITS = (4, 8, 16, 32)


def _rss_kb() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def backfill_days() -> int:
    raw = os.environ.get("BACKFILL_DAYS", str(DEFAULT_BACKFILL_DAYS))
    days = int(raw)
    if days < 1:
        raise ValueError("BACKFILL_DAYS must be >= 1")
    return days


def force_reload() -> bool:
    return os.environ.get("FORCE_RELOAD", "0") == "1"


def _retry(action, *, label: str):
    """Retry a UCAR or GPSJam call. Timeouts happen; a later attempt is enough."""
    last_error: Exception | None = None
    for attempt, wait in enumerate((0, *RETRY_WAITS), start=1):
        if wait:
            logger.warning("retrying %s in %ss (attempt %s)", label, wait, attempt)
            time.sleep(wait)
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 - public hosts fail in several ways
            last_error = exc
            logger.warning("%s failed: %s", label, exc)
    assert last_error is not None
    raise last_error


def list_directory(url: str) -> set[str]:
    import requests

    def fetch() -> set[str]:
        response = requests.get(
            url,
            timeout=(10, 60),
            allow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        )
        if response.status_code == 404:
            return set()
        if response.status_code != 200:
            response.raise_for_status()
            raise ValueError(f"unexpected response for {url}: {response.status_code}")
        parser = DirectoryLinks()
        parser.feed(response.text)
        parser.close()
        return {link for link in parser.links if link}

    return _retry(fetch, label=f"list {url}")


def bfrprf_url(provider: str, day: date) -> str | None:
    prefix = level2_prefix(provider, day)
    name = archive_name(LIVE_PRODUCT, day)
    if name not in list_directory(prefix):
        return None
    return prefix + name


def day_is_published(day: date, providers: tuple[str, ...] = PROVIDERS) -> bool:
    return all(bfrprf_url(provider, day) is not None for provider in providers)


def available_days(
    *,
    today: date | None = None,
    wanted: int | None = None,
) -> list[date]:
    """Most recent published ``bfrPrf`` days, oldest first."""
    wanted = backfill_days() if wanted is None else wanted
    cursor = yesterday_utc(today)
    found: list[date] = []
    looked = 0
    while len(found) < wanted and looked < LOOKBACK_LIMIT_DAYS:
        if day_is_published(cursor):
            found.append(cursor)
        cursor -= timedelta(days=1)
        looked += 1
        time.sleep(PAUSE_SECONDS)
    found.reverse()
    return found


def download_archive(url: str, dest: Path) -> int:
    import requests

    def fetch() -> int:
        bytes_written = 0
        with requests.get(
            url,
            stream=True,
            timeout=DOWNLOAD_TIMEOUT,
            allow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        ) as response:
            if response.status_code != 200:
                response.raise_for_status()
                raise ValueError(f"unexpected response for {url}: {response.status_code}")
            with dest.open("wb") as handle:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    bytes_written += len(chunk)
        return bytes_written

    return _retry(fetch, label=f"download {url}")


def fetch_gpsjam(day: date) -> str:
    return _retry(lambda: http_get_text(daily_csv_url(day)), label=f"gpsjam {day.isoformat()}")


def process_provider(provider: str, day: date) -> dict[str, Any]:
    url = bfrprf_url(provider, day)
    if url is None:
        raise FileNotFoundError(f"missing {LIVE_PRODUCT} for {provider} on {day.isoformat()}")
    with NamedTemporaryFile(suffix=".tar.gz") as tmp:
        path = Path(tmp.name)
        t_download = time.perf_counter()
        nbytes = download_archive(url, path)
        download_s = time.perf_counter() - t_download
        t_decode = time.perf_counter()
        with path.open("rb") as stream:
            rows, stats = counts_from_archive(stream, provider=provider, day=day.isoformat())
        decode_s = time.perf_counter() - t_decode
    time.sleep(PAUSE_SECONDS)
    return {
        "provider": provider,
        "url": url,
        "bytes": nbytes,
        "downloadSeconds": round(download_s, 3),
        "decodeSeconds": round(decode_s, 3),
        "maxRssKb": _rss_kb(),
        "counts": {row["regionId"]: int(row["count"]) for row in rows},
        "rows": rows,
        **stats,
    }


def process_day(store: LiveCountsStore, day: date, *, force: bool = False) -> dict[str, Any]:
    """Download, decode, and store one UTC day. A complete day is left unchanged."""
    iso = day.isoformat()
    if not force and store.day_is_complete(iso):
        logger.info("skipping complete live day %s", iso)
        existing = store.read_day(iso) or {}
        return {"date": iso, "skipped": True, "source": existing.get("source", SOURCE_LIVE)}

    started = time.perf_counter()
    provider_reports = []
    count_rows: list[dict[str, Any]] = []
    for provider in PROVIDERS:
        logger.info("pulling %s %s %s", provider, LIVE_PRODUCT, iso)
        report = process_provider(provider, day)
        count_rows.extend(report.pop("rows"))
        provider_reports.append(report)

    gpsjam_text = fetch_gpsjam(day)
    parse_gpsjam_csv(gpsjam_text)
    overlaps = overlap_by_region(parse_gpsjam_csv(gpsjam_text), SEED_REGIONS)
    store.write_gpsjam(iso, gpsjam_text)

    payload = {
        "date": iso,
        "source": SOURCE_LIVE,
        "product": LIVE_PRODUCT,
        "generatedAt": datetime.now(UTC).isoformat(),
        "providers": {report["provider"]: report for report in provider_reports},
        "counts": count_rows,
        "gpsjamOverlap": overlaps,
        "elapsedSeconds": round(time.perf_counter() - started, 3),
        "maxRssKb": _rss_kb(),
    }
    store.write_day(payload)
    logger.info("stored live day %s", iso)
    return {
        "date": iso,
        "skipped": False,
        "source": SOURCE_LIVE,
        "elapsedSeconds": payload["elapsedSeconds"],
        "maxRssKb": payload["maxRssKb"],
        "providers": {
            provider: {
                "bytes": report["bytes"],
                "downloadSeconds": report["downloadSeconds"],
                "decodeSeconds": report["decodeSeconds"],
                "profiles": report["profiles"],
                "kept": report["kept"],
                "counts": report["counts"],
            }
            for provider, report in payload["providers"].items()
        },
        "gpsjamOverlap": overlaps,
    }


def write_manifest(store: LiveCountsStore) -> dict[str, Any]:
    dates = store.list_days()
    payload = {
        "source": SOURCE_LIVE,
        "product": LIVE_PRODUCT,
        "updatedAt": datetime.now(UTC).isoformat(),
        "dates": dates,
        "from": dates[0] if dates else None,
        "to": dates[-1] if dates else None,
    }
    store.write_manifest(payload)
    return payload


def run_ingest(
    store: LiveCountsStore,
    *,
    days: list[date] | None = None,
    today: date | None = None,
    force: bool | None = None,
) -> dict[str, Any]:
    force = force_reload() if force is None else force
    if days is None:
        requested = os.environ.get("INGEST_DATE", "").strip()
        if requested:
            days = [parse_iso_date(requested)]
        else:
            days = available_days(today=today)
    results = [process_day(store, day, force=force) for day in days]
    manifest = write_manifest(store)
    return {
        "days": results,
        "manifest": manifest,
        "maxRssKb": _rss_kb(),
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    store = open_live_store()
    if store is None:
        raise SystemExit("set LIVE_COUNTS_BUCKET or LIVE_COUNTS_DIR")
    summary = run_ingest(store)
    print(json.dumps(summary, indent=2, sort_keys=True))
    failed = [row for row in summary["days"] if not row.get("skipped") and not row.get("date")]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
