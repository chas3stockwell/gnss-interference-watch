"""Durable compact store for live UCAR daily counts.

The Cloud Run demo keeps September–October 2026 in memory. Live days are
small JSON objects (one per UTC day) plus the matching GPSJam CSV. Raw
``bfrPrf`` archives are never retained.

``LIVE_COUNTS_DIR`` is a local directory, used by tests and a laptop run.
``LIVE_COUNTS_BUCKET`` is a Cloud Storage bucket. If neither is set, or the
bucket cannot be read, the demo serves seeded days only.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Protocol

from gnssiw.keys import gpsjam_cache_key

logger = logging.getLogger(__name__)

LIVE_COUNTS_DIR_ENV = "LIVE_COUNTS_DIR"
LIVE_COUNTS_BUCKET_ENV = "LIVE_COUNTS_BUCKET"
MANIFEST_NAME = "manifest.json"


def day_object_name(day: str) -> str:
    return f"days/{day}.json"


def gpsjam_object_name(day: str) -> str:
    return f"gpsjam/{day}.csv"


class LiveBackend(Protocol):
    def get_bytes(self, name: str) -> bytes | None: ...

    def put_bytes(self, name: str, payload: bytes, content_type: str) -> None: ...

    def list_days(self) -> list[str]: ...


class DirectoryBackend:
    """Filesystem stand-in for the Cloud Storage bucket."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        path = (self.root / name).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            raise ValueError(f"refusing path outside the live store: {name}")
        return path

    def get_bytes(self, name: str) -> bytes | None:
        path = self._path(name)
        if not path.is_file():
            return None
        return path.read_bytes()

    def put_bytes(self, name: str, payload: bytes, content_type: str) -> None:
        del content_type
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(payload)
        tmp.replace(path)

    def list_days(self) -> list[str]:
        folder = self.root / "days"
        if not folder.is_dir():
            return []
        days = []
        for path in folder.glob("*.json"):
            days.append(path.stem)
        return sorted(days)


class GcsBackend:
    """Cloud Storage bucket of compact daily objects."""

    def __init__(self, bucket: str, client: Any = None) -> None:
        if not bucket:
            raise ValueError("bucket name is required")
        self.bucket_name = bucket
        self._client = client

    def _bucket(self) -> Any:
        if self._client is None:
            from google.cloud import storage

            self._client = storage.Client()
        return self._client.bucket(self.bucket_name)

    def get_bytes(self, name: str) -> bytes | None:
        blob = self._bucket().blob(name)
        if not blob.exists():
            return None
        return blob.download_as_bytes()

    def put_bytes(self, name: str, payload: bytes, content_type: str) -> None:
        blob = self._bucket().blob(name)
        blob.upload_from_string(payload, content_type=content_type)

    def list_days(self) -> list[str]:
        days = []
        for blob in self._bucket().list_blobs(prefix="days/"):
            name = blob.name.rsplit("/", 1)[-1]
            if name.endswith(".json"):
                days.append(name[: -len(".json")])
        return sorted(days)


class LiveCountsStore:
    """Read and write compact live-day objects. Writes replace the same key."""

    def __init__(self, backend: LiveBackend) -> None:
        self.backend = backend

    def read_day(self, day: str) -> dict[str, Any] | None:
        raw = self.backend.get_bytes(day_object_name(day))
        if raw is None:
            return None
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"live day {day} is not a JSON object")
        return payload

    def write_day(self, payload: dict[str, Any]) -> None:
        day = str(payload["date"])
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        self.backend.put_bytes(day_object_name(day), body, "application/json")

    def list_days(self) -> list[str]:
        return self.backend.list_days()

    def read_gpsjam(self, day: str) -> str | None:
        raw = self.backend.get_bytes(gpsjam_object_name(day))
        if raw is None:
            return None
        return raw.decode("utf-8")

    def write_gpsjam(self, day: str, text: str) -> None:
        self.backend.put_bytes(
            gpsjam_object_name(day),
            text.encode("utf-8"),
            "text/csv; charset=utf-8",
        )

    def read_manifest(self) -> dict[str, Any]:
        raw = self.backend.get_bytes(MANIFEST_NAME)
        if raw is None:
            return {"dates": self.list_days()}
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("live manifest is not a JSON object")
        return payload

    def write_manifest(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        self.backend.put_bytes(MANIFEST_NAME, body, "application/json")

    def day_is_complete(self, day: str) -> bool:
        payload = self.read_day(day)
        if payload is None:
            return False
        providers = payload.get("providers") or {}
        if set(providers) != {"planetiq", "spire", "cosmic2"}:
            return False
        return self.read_gpsjam(day) is not None


class LiveGpsjamCache:
    """``TextCache`` over the compact GPSJam objects the daily job stores.

    Keys stay in the Cross-checker's ``gpsjam/date=YYYY-MM-DD/h3_4.csv`` form.
    """

    def __init__(self, store: LiveCountsStore) -> None:
        self.store = store

    def _day_from_key(self, key: str) -> str:
        prefix = "gpsjam/date="
        suffix = "/h3_4.csv"
        if not key.startswith(prefix) or not key.endswith(suffix):
            raise ValueError(f"unexpected GPSJam cache key: {key}")
        return key[len(prefix) : -len(suffix)]

    def get_text(self, key: str) -> str | None:
        return self.store.read_gpsjam(self._day_from_key(key))

    def put_text(self, key: str, text: str) -> None:
        self.store.write_gpsjam(self._day_from_key(key), text)


def cache_key_for(day: str) -> str:
    return gpsjam_cache_key(day)


def open_live_store(
    *,
    directory: str | None = None,
    bucket: str | None = None,
) -> LiveCountsStore | None:
    """Open the configured store, or ``None`` when live days are not configured."""
    directory = directory if directory is not None else os.environ.get(LIVE_COUNTS_DIR_ENV, "")
    bucket = bucket if bucket is not None else os.environ.get(LIVE_COUNTS_BUCKET_ENV, "")
    if directory:
        return LiveCountsStore(DirectoryBackend(Path(directory)))
    if bucket:
        try:
            return LiveCountsStore(GcsBackend(bucket))
        except Exception:
            logger.exception("could not open live counts bucket %s", bucket)
            return None
    return None
