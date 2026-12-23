"""BUFR quality filter, archive counts, and idempotent live-day writes."""

import io
import tarfile
from datetime import date
from pathlib import Path

from cloudrun.bufr_counts import (
    SOURCE_LIVE,
    counts_from_archive,
    quality_passes,
    reader_module,
)
from cloudrun.ingest import process_day
from cloudrun.live_store import DirectoryBackend, LiveCountsStore

from gnssiw.gpsjam import parse_gpsjam_csv

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "bufr"

GPSJAM_CSV = """hex,count_good_aircraft,count_bad_aircraft
8408c05ffffffff,10,1
"""


def _archive_bytes(members: dict[str, Path]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, path in members.items():
            data = path.read_bytes()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_quality_passes_rejects_only_the_non_nominal_summary_bit():
    # Bit 10 (L2C) and bit 3 (ascending) stay set on usable CDAAC profiles.
    assert quality_passes(0) is True
    assert quality_passes(64) is True
    assert quality_passes(8256) is True
    assert quality_passes(8192) is True
    # Bit 1 is the atmPrf bad-flag summary.
    assert quality_passes(36416) is False
    assert quality_passes(44608) is False
    assert quality_passes(None) is False


def test_real_bfrprf_fixtures_decode_lat_lon_and_quality():
    reader = reader_module()
    nominal = reader.bufr_profiles((FIXTURES / "nominal.bufr").read_bytes(), "nominal.bufr")
    baltic = reader.bufr_profiles((FIXTURES / "baltic.bufr").read_bytes(), "baltic.bufr")
    bad = reader.bufr_profiles((FIXTURES / "non_nominal.bufr").read_bytes(), "non_nominal.bufr")
    zero = reader.bufr_profiles((FIXTURES / "cosmic2_q0.bufr").read_bytes(), "cosmic2_q0.bufr")
    assert quality_passes(nominal[0]["quality"]) is True
    assert quality_passes(baltic[0]["quality"]) is True
    assert quality_passes(bad[0]["quality"]) is False
    assert quality_passes(zero[0]["quality"]) is True
    assert 53.0 <= baltic[0]["lat"] <= 66.0
    assert 9.0 <= baltic[0]["lon"] <= 30.5


def test_bfrprf_archive_counts_quality_passing_profiles_by_region():
    payload = _archive_bytes(
        {
            "bfrPrf_baltic.bufr": FIXTURES / "baltic.bufr",
            "bfrPrf_nominal.bufr": FIXTURES / "nominal.bufr",
            "bfrPrf_bad.bufr": FIXTURES / "non_nominal.bufr",
        }
    )
    rows, stats = counts_from_archive(io.BytesIO(payload), provider="planetiq", day="2026-12-22")
    by_region = {row["regionId"]: row["count"] for row in rows}
    assert stats["profiles"] == 3
    assert stats["kept"] == 2
    assert stats["rejected"] == 1
    assert by_region["baltic"] == 1
    assert by_region["black-sea"] == 0
    assert by_region["north-atlantic"] == 0
    assert by_region["north-pacific"] == 0
    assert all(row["source"] == SOURCE_LIVE for row in rows)
    assert all(row["pk"].endswith("#planetiq") for row in rows)


def test_rerunning_a_complete_day_does_not_change_stored_counts(tmp_path, monkeypatch):
    store = LiveCountsStore(DirectoryBackend(tmp_path))
    payload = _archive_bytes({"bfrPrf_baltic.bufr": FIXTURES / "baltic.bufr"})

    def fake_process(provider, day):
        rows, stats = counts_from_archive(
            io.BytesIO(payload), provider=provider, day=day.isoformat()
        )
        return {
            "provider": provider,
            "url": f"https://example.test/{provider}",
            "bytes": len(payload),
            "downloadSeconds": 0.01,
            "decodeSeconds": 0.01,
            "maxRssKb": 1,
            "counts": {row["regionId"]: int(row["count"]) for row in rows},
            "rows": rows,
            **stats,
        }

    monkeypatch.setattr("cloudrun.ingest.process_provider", fake_process)
    monkeypatch.setattr("cloudrun.ingest.fetch_gpsjam", lambda day: GPSJAM_CSV)
    parse_gpsjam_csv(GPSJAM_CSV)

    first = process_day(store, date(2026, 12, 22))
    stored = store.read_day("2026-12-22")
    second = process_day(store, date(2026, 12, 22))
    again = store.read_day("2026-12-22")

    assert first["skipped"] is False
    assert second["skipped"] is True
    assert stored is not None and again is not None
    assert stored["counts"] == again["counts"]
    assert stored["source"] == SOURCE_LIVE
    baltic = next(row for row in stored["counts"] if row["pk"] == "baltic#planetiq")
    assert baltic["count"] == 1
    assert store.read_gpsjam("2026-12-22") == GPSJAM_CSV
