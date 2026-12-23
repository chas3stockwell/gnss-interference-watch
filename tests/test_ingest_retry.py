"""The daily pull retries a timed-out UCAR download."""

from pathlib import Path

from cloudrun import ingest


def test_download_retries_a_timeout(tmp_path, monkeypatch):
    dest = tmp_path / "archive.tar.gz"
    attempts = {"count": 0}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def iter_content(self, _size):
            yield b"abc"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def fake_get(*_args, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise TimeoutError("Read timed out.")
        return FakeResponse()

    monkeypatch.setattr(ingest.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr("requests.get", fake_get)
    written = ingest.download_archive("https://example.test/bfrPrf.tar.gz", Path(dest))
    assert written == 3
    assert dest.read_bytes() == b"abc"
    assert attempts["count"] == 2
