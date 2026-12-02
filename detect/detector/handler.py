"""Detector Lambda (Part 2 · Detect). First state in the daily Step Functions run.

Input from the schedule (date optional; default yesterday UTC)::

    {"date": "YYYY-MM-DD"}

With that alone the function reads DailyCounts itself: for every region in the
Regions table and every provider it queries the trailing ``Z_WINDOW_DAYS``
window, fits the latitude-band baseline, scores the day, and writes the
results back (see :func:`score_window` and :func:`persist`).

The handler also accepts an inline ``series`` map, which is how the sample
event and the tests score fixed numbers without DynamoDB. Keys are DailyCounts
partition keys (``baltic#planetiq``). Values::

    {"count": 35, "expected": 251.0, "history": [1.0, 0.95, ...]}

``history`` is prior days' ratios, oldest first, excluding today.

Output (this object is the Cross-checker's input)::

    {
      "date": "YYYY-MM-DD",
      "windowDays": 30,
      "evaluated": <int>,
      "flagged": <int>,
      "anomalies": [
        {"date", "regionId", "provider", "count", "expected", "ratio", "z",
         "flagged", "streakDays", "baselineDays"}
      ],
      "streakDays": {"baltic#planetiq": 5},
      "scales": {"planetiq": 0.98},
      "skipped": [{"regionId", "provider", "reason"}],
      "mode": "stub" | "aws"
    }

``z`` is JSON ``null`` when the trailing window is shorter than
``MIN_HISTORY_DAYS``; those rows are not flagged. ``streakDays`` is the map the
Cross-checker reads for its two-day rule — Step Functions hands it this whole
object, so Detect filling it in is what makes the daily run end to end.
``scales`` is the day's fitted baseline multiplier per provider, worth showing
in the demo because it is what keeps the control regions near 1.0.

Writes, when the tables are configured and ``GNSSIW_STUB=0``:

* DailyCounts ``expected``, ``ratio``, and ``z`` on each scored row (UpdateItem,
  so Collect's ``count`` survives).
* Anomalies rows for the flagged ones, keyed ``date`` + ``region#provider``.
  ``gpsjamOverlap``, ``risk``, and ``summary`` stay with the Cross-checker.
"""

import logging
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from gnssiw.dates import parse_iso_date, yesterday_utc
from gnssiw.detection import (
    daily_scale,
    density_ratio,
    drop_streak,
    expected_profiles,
    is_flagged,
    quiet_history,
    rolling_zscore,
)
from gnssiw.keys import anomaly_sk, daily_counts_pk, split_daily_counts_pk
from gnssiw.models import PROVIDERS, Region
from gnssiw.regions import SEED_REGIONS
from gnssiw.runtime import stub_mode, trailing_window_days
from gnssiw.store import DetectStore

logger = logging.getLogger(__name__)

# Region types whose observed counts fit the day's baseline scale. Controls are
# chosen to be quiet, so they are the reference a hotspot is measured against.
REFERENCE_TYPES: tuple[str, ...] = ("control",)

NO_COVERAGE = "provider does not cover this latitude band"


def evaluate_series(
    *,
    region_id: str,
    provider: str,
    day: str,
    count: int,
    expected: float,
    history: list[float],
) -> dict[str, Any]:
    """Score one region/provider/day. Pure: no AWS calls.

    ``history`` is every prior ratio in the window. The z-score is taken
    against its quiet days only (:func:`~gnssiw.detection.quiet_history`), so
    a long event does not flatten its own baseline; the streak uses the whole
    series.
    """
    ratio = density_ratio(count, expected)
    baseline = quiet_history(history)
    z_score = rolling_zscore(ratio, baseline)
    return {
        "date": day,
        "regionId": region_id,
        "provider": provider,
        "count": count,
        "expected": expected,
        "ratio": ratio,
        "z": z_score,
        "flagged": is_flagged(ratio, z_score),
        "streakDays": drop_streak([*history, ratio]),
        "baselineDays": len(baseline),
    }


def _as_history(value: object) -> list[float]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("history must be a list of ratios")
    return [float(item) for item in value]


def score_series(day: str, series: dict[str, Any]) -> list[dict[str, Any]]:
    anomalies = []
    for pk, item in series.items():
        if not isinstance(item, dict):
            raise ValueError(f"series[{pk!r}] must be an object")
        region_id, provider = split_daily_counts_pk(str(pk))
        if "count" not in item or "expected" not in item:
            raise ValueError(f"series[{pk!r}] needs count and expected")
        anomalies.append(
            evaluate_series(
                region_id=region_id,
                provider=provider,
                day=day,
                count=int(item["count"]),
                expected=float(item["expected"]),
                history=_as_history(item.get("history")),
            )
        )
    return anomalies


def window_start(day: date, window_days: int) -> str:
    """First day of the trailing window. ``day`` itself is scored on top of it."""
    if window_days < 1:
        raise ValueError("window_days must be >= 1")
    return (day - timedelta(days=window_days)).isoformat()


def nominal_expectations(
    regions: Sequence[Region],
    providers: Sequence[str] = PROVIDERS,
) -> tuple[dict[tuple[str, str], float], list[dict[str, str]]]:
    """Unscaled expected counts per region and provider.

    The second return value lists the pairs that cannot be scored at all:
    COSMIC-2 flies at 24° inclination, so it never sees the Baltic and a
    ratio there would be a division by zero rather than a finding.
    """
    nominal: dict[tuple[str, str], float] = {}
    skipped: list[dict[str, str]] = []
    for region in regions:
        for provider in providers:
            expected = expected_profiles(
                provider,
                region.area_km2,
                center_lat=region.bbox.center_lat,
            )
            if expected <= 0:
                skipped.append(
                    {
                        "regionId": region.region_id,
                        "provider": provider,
                        "reason": NO_COVERAGE,
                    }
                )
                continue
            nominal[(region.region_id, provider)] = expected
    return nominal, skipped


def load_counts(
    store: DetectStore,
    regions: Sequence[Region],
    day: date,
    window_days: int,
    providers: Sequence[str] = PROVIDERS,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Query the trailing window of DailyCounts, keyed by partition key and date.

    One Query per region and provider that the provider can actually see — a
    dozen for the seed set.
    """
    nominal, _skipped = nominal_expectations(regions, providers)
    start = window_start(day, window_days)
    end = day.isoformat()
    counts: dict[str, dict[str, dict[str, Any]]] = {}
    for region_id, provider in sorted(nominal):
        pk = daily_counts_pk(region_id, provider)
        rows = store.query_counts(pk, start, end)
        counts[pk] = {str(row["date"]): row for row in rows if row.get("date")}
    return counts


def _fit_scales(
    *,
    regions: Sequence[Region],
    nominal: Mapping[tuple[str, str], float],
    counts: Mapping[str, Mapping[str, Mapping[str, Any]]],
    days: Sequence[str],
    providers: Sequence[str],
    reference_types: Sequence[str],
) -> dict[tuple[str, str], float]:
    """One baseline multiplier per provider and day, fitted on the controls."""
    references = [region for region in regions if region.type in reference_types]
    scales: dict[tuple[str, str], float] = {}
    for provider in providers:
        for day in days:
            observations: list[tuple[float, float]] = []
            for region in references:
                expected = nominal.get((region.region_id, provider))
                if expected is None:
                    continue
                row = counts.get(daily_counts_pk(region.region_id, provider), {}).get(day)
                if row is None or row.get("count") is None:
                    continue
                observations.append((expected, float(row["count"])))
            fitted = daily_scale(observations)
            if fitted is None:
                # No usable control that day: fall back to the nominal level.
                logger.info("no control counts to scale %s on %s", provider, day)
            scales[(provider, day)] = 1.0 if fitted is None else fitted
    return scales


def score_window(
    *,
    day: str,
    window_days: int,
    regions: Sequence[Region],
    counts: Mapping[str, Mapping[str, Mapping[str, Any]]],
    providers: Sequence[str] = PROVIDERS,
    reference_types: Sequence[str] = REFERENCE_TYPES,
) -> dict[str, Any]:
    """Score ``day`` against the stored window. Pure: no AWS calls.

    ``counts`` is ``{"baltic#planetiq": {"2026-10-04": {"count": 35}, ...}}``,
    which is what :func:`load_counts` returns. A date with no row is left out
    of the history rather than counted as zero: a missing row means nothing was
    ingested that day, not that the region went dark.
    """
    nominal, skipped = nominal_expectations(regions, providers)
    first = window_start(parse_iso_date(day), window_days)
    days = sorted(
        {
            stored_day
            for rows in counts.values()
            for stored_day in rows
            if first <= stored_day <= day
        }
    )
    scales = _fit_scales(
        regions=regions,
        nominal=nominal,
        counts=counts,
        days=days,
        providers=providers,
        reference_types=reference_types,
    )

    anomalies: list[dict[str, Any]] = []
    streaks: dict[str, int] = {}
    for region_id, provider in sorted(nominal):
        rows = counts.get(daily_counts_pk(region_id, provider), {})
        ratios: dict[str, float] = {}
        for stored_day in days:
            stored_row = rows.get(stored_day)
            if stored_row is None or stored_row.get("count") is None:
                continue
            expected = nominal[(region_id, provider)] * scales[(provider, stored_day)]
            ratios[stored_day] = density_ratio(int(stored_row["count"]), expected)
        if day not in ratios:
            continue
        # Same scoring as the inline-series path, so there is one rule.
        row = evaluate_series(
            region_id=region_id,
            provider=provider,
            day=day,
            count=int(rows[day]["count"]),
            expected=nominal[(region_id, provider)] * scales[(provider, day)],
            history=[ratios[stored_day] for stored_day in days if stored_day < day],
        )
        anomalies.append(row)
        streaks[anomaly_sk(region_id, provider)] = row["streakDays"]
    return {
        "anomalies": anomalies,
        "streakDays": streaks,
        "scales": {
            provider: scales[(provider, day)] for provider in providers if (provider, day) in scales
        },
        "skipped": skipped,
    }


def persist(store: DetectStore, anomalies: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Write ratios and z-scores back, and the flagged rows to Anomalies."""
    scored = 0
    flagged = 0
    for row in anomalies:
        region_id = str(row["regionId"])
        provider = str(row["provider"])
        store.save_scores(
            daily_counts_pk(region_id, provider),
            str(row["date"]),
            expected=float(row["expected"]),
            ratio=float(row["ratio"]),
            z_score=None if row.get("z") is None else float(row["z"]),
        )
        scored += 1
        if not row.get("flagged"):
            continue
        store.upsert_anomaly(
            {
                "date": str(row["date"]),
                "sk": anomaly_sk(region_id, provider),
                "regionId": region_id,
                "provider": provider,
                "count": int(row["count"]),
                "expected": float(row["expected"]),
                "ratio": float(row["ratio"]),
                "z": None if row.get("z") is None else float(row["z"]),
                "flagged": True,
                "streakDays": int(row.get("streakDays", 1)),
            }
        )
        flagged += 1
    return {"scored": scored, "flagged": flagged}


def default_store() -> DetectStore | None:
    """The configured tables, or ``None`` in stub mode / without the env vars."""
    if stub_mode():
        return None
    return DetectStore.from_env()


def run(
    event: dict[str, Any] | None,
    *,
    store: DetectStore | None = None,
    regions: Sequence[Region] | None = None,
) -> dict[str, Any]:
    payload = event or {}
    day = parse_iso_date(payload["date"]) if payload.get("date") else yesterday_utc()
    window = trailing_window_days()
    active = default_store() if store is None else store
    series = payload.get("series")

    if series is not None:
        if not isinstance(series, dict):
            raise ValueError("series must be an object")
        anomalies = score_series(day.isoformat(), series)
        scored: dict[str, Any] = {
            "anomalies": anomalies,
            "streakDays": {
                anomaly_sk(str(row["regionId"]), str(row["provider"])): row["streakDays"]
                for row in anomalies
            },
            "scales": {},
            "skipped": [],
        }
    elif active is None:
        logger.info("stub mode: DailyCounts not read for %s (window=%s)", day.isoformat(), window)
        scored = {"anomalies": [], "streakDays": {}, "scales": {}, "skipped": []}
    else:
        region_list = (
            list(regions) if regions is not None else (active.list_regions() or list(SEED_REGIONS))
        )
        scored = score_window(
            day=day.isoformat(),
            window_days=window,
            regions=region_list,
            counts=load_counts(active, region_list, day, window),
        )

    if active is not None and scored["anomalies"]:
        written = persist(active, scored["anomalies"])
        logger.info("stored %s scores, %s flagged", written["scored"], written["flagged"])

    return {
        "date": day.isoformat(),
        "windowDays": window,
        "evaluated": len(scored["anomalies"]),
        "flagged": sum(1 for row in scored["anomalies"] if row["flagged"]),
        "anomalies": scored["anomalies"],
        "streakDays": scored["streakDays"],
        "scales": scored["scales"],
        "skipped": scored["skipped"],
        "mode": "stub" if stub_mode() else "aws",
    }


def handler(event: dict[str, Any] | None, context: object) -> dict[str, Any]:
    del context
    return run(event)
