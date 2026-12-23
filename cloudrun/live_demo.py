"""Load scored live UCAR days into the Cloud Run demo store."""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Any

from cloudrun.bufr_counts import SOURCE_LIVE, SOURCE_SEEDED
from cloudrun.handlers import cross_checker, detector
from cloudrun.live_store import LiveCountsStore, LiveGpsjamCache, open_live_store
from cloudrun.memory import memory_store
from cloudrun.seed import DEMO_WINDOW_DAYS, SEED_END, SEED_START
from gnssiw.dates import parse_iso_date
from gnssiw.gpsjam import GpsjamCache, http_get_text
from gnssiw.regions import SEED_REGIONS
from gnssiw.store import DetectStore

logger = logging.getLogger(__name__)


def day_source(day: str, live_dates: set[str]) -> str:
    if day in live_dates:
        return SOURCE_LIVE
    parsed = parse_iso_date(day)
    if SEED_START <= parsed <= SEED_END:
        return SOURCE_SEEDED
    return "none"


def score_live_days(live_store: LiveCountsStore) -> tuple[DetectStore, list[str]]:
    """Score stored live counts on their own window so October seed ratios stay out."""
    dates = live_store.list_days()
    scored = memory_store()
    for region in SEED_REGIONS:
        scored.put_region(region)
    for day in dates:
        payload = live_store.read_day(day)
        if payload is None:
            continue
        for row in payload.get("counts") or []:
            scored.daily_counts.put_item(
                Item={
                    "pk": row["pk"],
                    "date": row["date"],
                    "count": int(row["count"]),
                    "expected": float(row["expected"]),
                    "provider": row["provider"],
                    "regionId": row["regionId"],
                    "source": SOURCE_LIVE,
                    "product": row.get("product", "bfrPrf"),
                }
            )

    cache = GpsjamCache(LiveGpsjamCache(live_store), http_get_text)
    previous_window = os.environ.get("Z_WINDOW_DAYS")
    os.environ["Z_WINDOW_DAYS"] = DEMO_WINDOW_DAYS
    try:
        for day in dates:
            detected = detector.run({"date": day}, store=scored, regions=list(SEED_REGIONS))
            payload = live_store.read_day(day) or {}
            overlap = payload.get("gpsjamOverlap")
            event: dict[str, Any] = {
                "date": day,
                "anomalies": detected["anomalies"],
                "streakDays": detected["streakDays"],
            }
            if overlap:
                event["gpsjamOverlap"] = overlap
            cross_checker.run(event, store=scored, gpsjam=cache)
    finally:
        if previous_window is None:
            os.environ.pop("Z_WINDOW_DAYS", None)
        else:
            os.environ["Z_WINDOW_DAYS"] = previous_window
    return scored, dates


def merge_live_days(store: DetectStore, live_scored: DetectStore, dates: list[str]) -> None:
    """Copy scored live rows into the demo store, replacing any same-day seed row."""
    live_keys = set(dates)
    for item in live_scored.daily_counts.items.values():
        if str(item.get("date")) in live_keys:
            store.daily_counts.put_item(Item=dict(item))
    for item in live_scored.anomalies.items.values():
        if str(item.get("date")) in live_keys:
            store.anomalies.put_item(Item=dict(item))


def apply_live_days(
    store: DetectStore,
    live_store: LiveCountsStore | None = None,
) -> dict[str, Any]:
    """Merge live days into ``store``. Missing configuration leaves seed data alone."""
    active = live_store if live_store is not None else open_live_store()
    meta: dict[str, Any] = {
        "liveDates": [],
        "liveFrom": None,
        "liveTo": None,
        "manifestUpdatedAt": None,
        "sourceLive": SOURCE_LIVE,
        "sourceSeeded": SOURCE_SEEDED,
    }
    if active is None:
        return meta
    try:
        manifest = active.read_manifest()
        live_scored, dates = score_live_days(active)
    except Exception:
        logger.exception("live days could not be loaded; serving seeded demo data only")
        return meta
    if dates:
        merge_live_days(store, live_scored, dates)
    meta["liveDates"] = dates
    meta["liveFrom"] = dates[0] if dates else None
    meta["liveTo"] = dates[-1] if dates else None
    meta["manifestUpdatedAt"] = manifest.get("updatedAt")
    return meta


def default_demo_date(live_dates: list[str], fallback: str) -> str:
    return live_dates[-1] if live_dates else fallback


def seeded_bounds() -> tuple[date, date]:
    return SEED_START, SEED_END
