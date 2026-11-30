"""Truncated and over-long artifact downloads (Content-Length vs bytes received)."""

import hashlib
import http.client
import io
import zipfile
from pathlib import Path

import pytest

from euinvoice.errors import ArtifactIntegrityError, ArtifactsNotAvailableError
from euinvoice.validation import artifacts
from euinvoice.validation.artifacts import Source

DEMO: artifacts.SourceName = "cen-ubl"


def _archive() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("top/a.xml", b"<a/>" * 50)
    return buf.getvalue()


ARCHIVE = _archive()


def make_source(name: str, payload: bytes) -> Source:
    return Source(
        name=name,
        version="1.0",
        url=f"https://example.com/{name}.zip",
        sha256=hashlib.sha256(payload).hexdigest(),
        license="MIT",
        members=("*",),
    )


class _Response(io.BytesIO):
    """A response with a declared Content-Length (``None`` = header absent)."""

    def __init__(self, body: bytes, declared: str | None) -> None:
        super().__init__(body)
        self.headers = http.client.HTTPMessage()
        if declared is not None:
            self.headers["Content-Length"] = declared


def _serve_with_length(monkeypatch: pytest.MonkeyPatch, body: bytes, declared: str | None) -> None:
    monkeypatch.setattr(artifacts, "_open_url", lambda url: _Response(body, declared))


def test_short_download_is_not_available_and_leaves_no_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = make_source(DEMO, ARCHIVE)
    _serve_with_length(monkeypatch, ARCHIVE[:-5], str(len(ARCHIVE)))

    with pytest.raises(ArtifactsNotAvailableError, match=f"{len(ARCHIVE) - 5} of {len(ARCHIVE)} bytes") as info:
        artifacts.fetch(root=tmp_path, sources={DEMO: src})

    assert artifacts.FETCH_COMMAND in str(info.value)
    assert list((tmp_path / DEMO).iterdir()) == []


def test_full_length_wrong_digest_stays_integrity_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = ARCHIVE[:-1] + b"!"
    _serve_with_length(monkeypatch, body, str(len(body)))
    with pytest.raises(ArtifactIntegrityError):
        artifacts.fetch(root=tmp_path, sources={DEMO: make_source(DEMO, ARCHIVE)})


def test_longer_than_declared_stays_integrity_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_with_length(monkeypatch, ARCHIVE + b"x", str(len(ARCHIVE)))
    with pytest.raises(ArtifactIntegrityError):
        artifacts.fetch(root=tmp_path, sources={DEMO: make_source(DEMO, ARCHIVE)})


@pytest.mark.parametrize("declared", [None, "", "abc", "-1", "\u00b2"])
def test_missing_or_malformed_content_length_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: str | None
) -> None:
    _serve_with_length(monkeypatch, ARCHIVE, declared)
    artifacts.fetch(root=tmp_path, sources={DEMO: make_source(DEMO, ARCHIVE)})
    assert (tmp_path / DEMO / "1.0").is_dir()


def test_incomplete_read_is_not_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Truncating(_Response):
        def read(self, size: int | None = -1) -> bytes:
            raise http.client.IncompleteRead(b"partial", 5)

    monkeypatch.setattr(artifacts, "_open_url", lambda url: Truncating(b"", str(len(ARCHIVE))))

    with pytest.raises(ArtifactsNotAvailableError) as info:
        artifacts.fetch(root=tmp_path, sources={DEMO: make_source(DEMO, ARCHIVE)})

    assert artifacts.FETCH_COMMAND in str(info.value)
    assert list((tmp_path / DEMO).iterdir()) == []
