"""GPSJam daily-file helpers (Part 3 · Alert & Show).

GPSJam publishes one CSV per UTC day. The format below matches the public
files as of late 2026; confirm the header before relying on a new download.

* Manifest (latest date): ``https://gpsjam.org/data/manifest.csv``
* Daily cells: ``https://gpsjam.org/data/YYYY-MM-DD-h3_4.csv``
* Header: ``hex,count_good_aircraft,count_bad_aircraft``
* Cells are H3 resolution 4.

GPSJam's own bad-aircraft percent (FAQ) is
``100 * (count_bad_aircraft - 1) / (count_good_aircraft + count_bad_aircraft)``.
A cell is **high** above 10%, **medium** from 2% through 10%, and **low**
below 2%. Overlap for a region is the fraction of *its* cells that are high.
A cell belongs to a region when its H3 centroid falls inside the region's box.

The ``h3`` package is imported only inside :func:`cell_centroid`, so parsing
and the risk rules still run in an environment that has not installed it.
The Cross-checker's requirements install it.
"""

import csv
import gzip
import io
import logging
import os
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any, Protocol

from gnssiw.keys import gpsjam_cache_key
from gnssiw.models import Region
from gnssiw.risk import pearson

logger = logging.getLogger(__name__)

GPSJAM_DATA_ROOT = "https://gpsjam.org/data"
HIGH_FRACTION = 0.10
MEDIUM_FRACTION = 0.02
H3_RESOLUTION = 4
PROFILES_BUCKET_ENV = "PROFILES_BUCKET"
_USER_AGENT = "gnss-interference-watch/0.1 (educational)"


def daily_csv_url(day: date) -> str:
    return f"{GPSJAM_DATA_ROOT}/{day.isoformat()}-h3_4.csv"


def manifest_url() -> str:
    return f"{GPSJAM_DATA_ROOT}/manifest.csv"


def bad_fraction(good: int, bad: int) -> float | None:
    """GPSJam's denoised bad-aircraft fraction, or ``None`` if nobody flew the cell."""
    if good < 0 or bad < 0:
        raise ValueError("aircraft counts must be >= 0")
    total = good + bad
    if total == 0:
        return None
    return (bad - 1) / total


def gpsjam_level(good: int, bad: int) -> str:
    """``low``, ``medium``, or ``high`` using GPSJam's published cutoffs."""
    fraction = bad_fraction(good, bad)
    if fraction is None or fraction < MEDIUM_FRACTION:
        return "low"
    if fraction > HIGH_FRACTION:
        return "high"
    return "medium"


def parse_gpsjam_csv(text: str) -> list[dict[str, object]]:
    """Parse a daily CSV into ``{hex, good, bad, level}`` rows."""
    reader = csv.DictReader(io.StringIO(text.strip()))
    fields = reader.fieldnames or []
    required = {"hex", "count_good_aircraft", "count_bad_aircraft"}
    if not required.issubset(set(fields)):
        raise ValueError(f"unexpected GPSJam CSV header: {fields!r}")
    rows: list[dict[str, object]] = []
    for raw in reader:
        hex_id = str(raw["hex"]).strip()
        if not hex_id:
            continue
        good = int(raw["count_good_aircraft"])
        bad = int(raw["count_bad_aircraft"])
        rows.append(
            {
                "hex": hex_id,
                "good": good,
                "bad": bad,
                "level": gpsjam_level(good, bad),
            }
        )
    return rows


def overlap_fraction(levels: list[str]) -> float:
    """Fraction of cells marked ``high``. No cells means no agreement (0.0)."""
    if not levels:
        return 0.0
    unknown = [level for level in levels if level not in {"low", "medium", "high"}]
    if unknown:
        raise ValueError(f"unknown GPSJam levels: {unknown}")
    return sum(1 for level in levels if level == "high") / len(levels)


def cell_centroid(hex_id: str) -> tuple[float, float]:
    """Latitude and longitude of an H3 resolution-4 cell.

    Raises :class:`ValueError` for an id ``h3`` does not accept or for a cell
    at another resolution. GPSJam's daily file is resolution 4; a coarser cell
    would cover a whole sea and a finer one is not what the file claims.
    """
    import h3

    if not h3.is_valid_cell(hex_id):
        raise ValueError(f"invalid H3 cell: {hex_id!r}")
    resolution = h3.get_resolution(hex_id)
    if resolution != H3_RESOLUTION:
        raise ValueError(f"expected H3 resolution {H3_RESOLUTION}, got {resolution} for {hex_id}")
    lat, lon = h3.cell_to_latlng(hex_id)
    return float(lat), float(lon)


def overlap_by_region(
    rows: Sequence[Mapping[str, object]],
    regions: Sequence[Region],
) -> dict[str, float]:
    """Overlap for each region: fraction of in-box cells whose level is ``high``.

    A cell is in the region when its centroid is inside the inclusive box.
    Cells that are not resolution-4 H3 are skipped, not counted. A region with
    no cells scores ``0.0``, which cannot reach High on its own.
    """
    located: list[tuple[float, float, str]] = []
    for row in rows:
        hex_id = str(row["hex"])
        try:
            lat, lon = cell_centroid(hex_id)
        except ValueError:
            logger.warning("skipping GPSJam cell %s", hex_id)
            continue
        located.append((lat, lon, str(row["level"])))

    overlaps: dict[str, float] = {}
    for region in regions:
        levels = [level for lat, lon, level in located if region.bbox.contains(lat, lon)]
        overlaps[region.region_id] = overlap_fraction(levels)
    return overlaps


def paired_correlation(ratios: Sequence[float], overlaps: Sequence[float]) -> float | None:
    """Pearson r of daily density ratios against that day's GPSJam overlap.

    Needs the same rules as :func:`gnssiw.risk.pearson`: at least three pairs,
    and ``None`` when either series does not vary. Jamming pushes the ratio
    down while overlap goes up, so agreement usually shows up as a negative r.
    """
    if len(ratios) != len(overlaps):
        raise ValueError("ratios and overlaps must be the same length")
    return pearson([float(value) for value in ratios], [float(value) for value in overlaps])


class TextCache(Protocol):
    """The slice of an object store the GPSJam cache uses."""

    def get_text(self, key: str) -> str | None: ...

    def put_text(self, key: str, text: str) -> None: ...


class S3TextCache:
    """Get and put UTF-8 objects in the profiles bucket. boto3 stays lazy."""

    def __init__(self, bucket: str, client: Any = None) -> None:
        if not bucket:
            raise ValueError("bucket name is required")
        self.bucket = bucket
        self._client = client

    def _s3(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("s3")
        return self._client

    def get_text(self, key: str) -> str | None:
        try:
            obj = self._s3().get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            response = getattr(exc, "response", None)
            code = ""
            if isinstance(response, dict):
                code = str(response.get("Error", {}).get("Code", ""))
            if code in {"NoSuchKey", "404", "NotFound", "NoSuchBucket"}:
                return None
            raise
        body = obj["Body"].read()
        if isinstance(body, str):
            return body
        return body.decode("utf-8")

    def put_text(self, key: str, text: str) -> None:
        self._s3().put_object(
            Bucket=self.bucket,
            Key=key,
            Body=text.encode("utf-8"),
            ContentType="text/csv; charset=utf-8",
        )


def decode_http_body(payload: bytes, content_encoding: str = "") -> str:
    """Turn a response body into text.

    gpsjam.org sends ``Content-Encoding: gzip`` even when the client did not
    ask for it, and :mod:`urllib` does not decompress that. A body that starts
    with the gzip magic bytes is inflated; anything else is treated as UTF-8.
    """
    encoding = content_encoding.lower()
    if "gzip" in encoding or payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)
    return payload.decode("utf-8")


def http_get_text(url: str, *, timeout: float = 30) -> str:
    """GET ``url`` and return the body as text. Used for the daily GPSJam CSV."""
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    # url is daily_csv_url, not a caller-supplied address.
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
        encoding = response.headers.get("Content-Encoding") or ""
    if isinstance(payload, str):
        return payload
    return decode_http_body(payload, encoding)


class GpsjamCache:
    """Daily CSV from the object cache, downloading and storing it on a miss.

    ``fetch`` is ``url -> text``. Tests pass a fake; the live function uses
    :func:`http_get_text`. The object is cached only after
    :func:`parse_gpsjam_csv` accepts it, so a bad download is not stuck in S3.
    """

    def __init__(self, cache: TextCache, fetch: Callable[[str], str]) -> None:
        self._cache = cache
        self._fetch = fetch

    def get_cached(self, day: date) -> str | None:
        """Return the stored CSV, or ``None``. Does not download."""
        return self._cache.get_text(gpsjam_cache_key(day.isoformat()))

    def csv_text(self, day: date) -> str:
        """Return the day's CSV, from the cache when it is already there."""
        key = gpsjam_cache_key(day.isoformat())
        cached = self._cache.get_text(key)
        if cached is not None:
            return cached
        downloaded = self._fetch(daily_csv_url(day))
        if not isinstance(downloaded, str) or not downloaded.strip():
            raise ValueError(f"empty GPSJam download for {day.isoformat()}")
        parse_gpsjam_csv(downloaded)
        self._cache.put_text(key, downloaded)
        return downloaded


def default_gpsjam() -> GpsjamCache:
    """Cache in ``PROFILES_BUCKET`` and download from GPSJam. Live mode only."""
    bucket = os.environ.get(PROFILES_BUCKET_ENV, "")
    if not bucket:
        raise RuntimeError(f"{PROFILES_BUCKET_ENV} is not configured")
    return GpsjamCache(S3TextCache(bucket), http_get_text)
