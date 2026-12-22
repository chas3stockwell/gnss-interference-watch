"""Pre-seed September–October 2026 demo counts and score them with the real pipeline.

Counts follow each provider's latitude-band baseline so a quiet day lands near
ratio 1.0 after the control-region scale fit. From 3 October the Baltic and
Black Sea drop to about 0.12×, which the Detector flags and the Cross-checker
scores High once GPSJam overlap and a two-day streak agree.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

from cloudrun.handlers import cross_checker, detector
from cloudrun.memory import memory_store
from gnssiw.detection import expected_profiles
from gnssiw.keys import daily_counts_pk
from gnssiw.models import PROVIDERS
from gnssiw.regions import SEED_REGIONS
from gnssiw.store import DetectStore

DEMO_DATE = "2026-10-04"
SEED_START = date(2026, 9, 1)
SEED_END = date(2026, 10, 31)
JAM_START = date(2026, 10, 3)
JAM_FACTOR = 0.12
# Day-to-day wobble so a quiet window has variance and a defined z-score.
JITTER = (1.0, 1.04, 0.97, 1.02, 0.99, 1.05, 0.96)
HOTSPOT_IDS = frozenset({"baltic", "black-sea"})
GPSJAM_OVERLAP = {
    "baltic": 0.42,
    "black-sea": 0.31,
    "north-atlantic": 0.02,
    "north-pacific": 0.01,
}
# Wider than the Lambda default so an October-long drop still has September
# quiet days in the trailing window.
DEMO_WINDOW_DAYS = "45"


def _days(start: date, end: date) -> list[date]:
    span = (end - start).days
    return [start + timedelta(days=offset) for offset in range(span + 1)]


def _count_for(region_id: str, nominal: float, day: date, phase: int) -> int:
    factor = JITTER[(day.toordinal() + phase) % len(JITTER)]
    if region_id in HOTSPOT_IDS and day >= JAM_START:
        factor *= JAM_FACTOR
    return max(0, round(nominal * factor))


def populate_counts(store: DetectStore) -> None:
    """Write seed regions and unscaled DailyCounts for every covered pair."""
    for region in SEED_REGIONS:
        store.put_region(region)
    for phase, region in enumerate(SEED_REGIONS):
        for provider in PROVIDERS:
            nominal = expected_profiles(
                provider,
                region.area_km2,
                center_lat=region.bbox.center_lat,
            )
            if nominal <= 0:
                continue
            pk = daily_counts_pk(region.region_id, provider)
            for day in _days(SEED_START, SEED_END):
                store.daily_counts.put_item(
                    Item={
                        "pk": pk,
                        "date": day.isoformat(),
                        "count": _count_for(region.region_id, nominal, day, phase),
                        "expected": nominal,
                    }
                )


def _overlaps_for(day: date) -> dict[str, float]:
    if day < JAM_START:
        return {region_id: 0.02 for region_id in GPSJAM_OVERLAP}
    return dict(GPSJAM_OVERLAP)


def score_seeded_days(store: DetectStore) -> None:
    """Run the Detector and Cross-checker for every seeded day."""
    previous_window = os.environ.get("Z_WINDOW_DAYS")
    os.environ["Z_WINDOW_DAYS"] = DEMO_WINDOW_DAYS
    try:
        for day in _days(SEED_START, SEED_END):
            detected = detector.run(
                {"date": day.isoformat()}, store=store, regions=list(SEED_REGIONS)
            )
            cross_checker.run(
                {
                    "date": day.isoformat(),
                    "anomalies": detected["anomalies"],
                    "streakDays": detected["streakDays"],
                    "gpsjamOverlap": _overlaps_for(day),
                },
                store=store,
            )
    finally:
        if previous_window is None:
            os.environ.pop("Z_WINDOW_DAYS", None)
        else:
            os.environ["Z_WINDOW_DAYS"] = previous_window


def build_demo_store() -> DetectStore:
    """In-memory store filled with scored September–October 2026 demo rows."""
    store = memory_store()
    populate_counts(store)
    score_seeded_days(store)
    return store
