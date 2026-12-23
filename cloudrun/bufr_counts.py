"""Turn a UCAR ``bfrPrf`` archive into the DailyCounts rows the Detector reads.

CDAAC builds each ``bfrPrf`` message from the matching ``atmPrf`` profile, so
the BUFR product carries the same occultation latitude, longitude, and quality
decision. The AWS Reader still counts quality-passing ``atmPrf`` only, because
wetPf2 and BUFR can describe those same occultations. This Cloud Run job uses
``bfrPrf`` alone: it is about 50–70 MB per provider-day versus about 1–2 GB
for ``atmPrf``.

Quality follows WMO BUFR flag table 0 33 039. Bit 1 (the high bit of the
16-bit field) is the summary ``non-nominal quality`` flag. UCAR sets that bit
when the source ``atmPrf`` ``bad`` flag is set. Other bits, including bit 3
(ascending occultation) and bit 10 (L2C), stay set on usable profiles and
must not be treated as a reject.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, BinaryIO

from gnssiw.detection import expected_profiles
from gnssiw.keys import daily_counts_pk
from gnssiw.regions import SEED_REGIONS, region_by_id

ROOT = Path(__file__).resolve().parents[1]
READER_PATH = ROOT / "collect" / "reader" / "handler.py"

# BUFR bit 1 of a 16-bit flag table is the most-significant bit.
NON_NOMINAL_QUALITY_BIT = 1 << 15

SOURCE_LIVE = "ucar-bfrPrf"
SOURCE_SEEDED = "seeded"
LIVE_PRODUCT = "bfrPrf"

_READER: Any = None


def reader_module() -> Any:
    """Load the Collect Reader by path so its decode helpers stay the source of truth."""
    global _READER
    if _READER is None:
        spec = importlib.util.spec_from_file_location("cloudrun_reader_handler", READER_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {READER_PATH}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["cloudrun_reader_handler"] = module
        spec.loader.exec_module(module)
        _READER = module
    return _READER


def quality_passes(quality: object) -> bool:
    """True when the BUFR summary quality bit is clear.

    ``None`` (missing) is rejected, matching a profile the Detector should
    not count. Integer ``0`` is a pass: every quality bit is clear.
    """
    if quality is None or isinstance(quality, bool):
        return False
    try:
        flags = int(quality)
    except (TypeError, ValueError):
        return False
    return (flags & NON_NOMINAL_QUALITY_BIT) == 0


def decode_bfrprf_archive(stream: BinaryIO) -> list[dict[str, Any]]:
    """Decode every ``bfrPrf`` member. Does not apply the quality filter."""
    return reader_module().read_archive(stream, LIVE_PRODUCT)


def tag_profiles(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reader = reader_module()
    return [reader.tag_profile(profile) for profile in profiles]


def count_rows(
    profiles: list[dict[str, Any]],
    *,
    provider: str,
    day: str,
) -> list[dict[str, Any]]:
    """Quality-filter, tag, and count profiles. Empty seed regions stay at 0."""
    kept = [profile for profile in profiles if quality_passes(profile.get("quality"))]
    tagged = tag_profiles(kept)
    reader = reader_module()
    rows = reader.aggregate_counts(tagged, provider=provider, day=day, include_empty=True)
    enriched = []
    for row in rows:
        region = region_by_id(row["regionId"])
        if region is None:
            raise ValueError(f"unknown region on a count row: {row['regionId']!r}")
        enriched.append(
            {
                **row,
                "expected": expected_profiles(
                    provider,
                    region.area_km2,
                    center_lat=region.bbox.center_lat,
                ),
                "source": SOURCE_LIVE,
                "product": LIVE_PRODUCT,
            }
        )
    return enriched


def counts_from_archive(
    stream: BinaryIO,
    *,
    provider: str,
    day: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Decode one archive and return DailyCounts rows plus decode tallies."""
    profiles = decode_bfrprf_archive(stream)
    rows = count_rows(profiles, provider=provider, day=day)
    kept = sum(1 for profile in profiles if quality_passes(profile.get("quality")))
    stats = {
        "profiles": len(profiles),
        "kept": kept,
        "rejected": len(profiles) - kept,
        "tagged": sum(int(row["count"]) for row in rows),
    }
    return rows, stats


def empty_count_rows(provider: str, day: str) -> list[dict[str, Any]]:
    """Zero rows for every seed region. Used only in tests."""
    rows = []
    for region in SEED_REGIONS:
        rows.append(
            {
                "pk": daily_counts_pk(region.region_id, provider),
                "date": day,
                "count": 0,
                "provider": provider,
                "regionId": region.region_id,
                "expected": expected_profiles(
                    provider,
                    region.area_km2,
                    center_lat=region.bbox.center_lat,
                ),
                "source": SOURCE_LIVE,
                "product": LIVE_PRODUCT,
            }
        )
    return rows
