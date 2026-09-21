from __future__ import annotations

import hashlib
import io
import os
import urllib.error
from pathlib import Path
from typing import Any, Self

import pytest

from scripts.ci import pinned_https_download as download

ROOT = Path(__file__).resolve().parents[1]
PREPARE = ROOT / "scripts" / "ci" / "prepare-enterprise-web-test-uncached.ps1"


class _Response:
    def __init__(self, payload: bytes, *, final_url: str = "https://example.test/file.zip") -> None:
        self._stream = io.BytesIO(payload)
        self._final_url = final_url

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        return self._stream.read(size)

    def geturl(self) -> str:
        return self._final_url


def _install_response(monkeypatch: pytest.MonkeyPatch, response: _Response) -> None:
    def fake_urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        return response

    monkeypatch.setattr("scripts.ci.pinned_https_download.urllib.request.urlopen", fake_urlopen)


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _temporary_entries(parent: Path) -> list[Path]:
    return [item for item in parent.iterdir() if item.name.startswith(".")]


def test_streamed_pinned_download_publishes_only_exact_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"repository-pinned-payload" * 100
    _install_response(monkeypatch, _Response(payload))
    destination = tmp_path / "artifact.zip"

    download.download_pinned_https(
        "https://example.test/file.zip",
        destination,
        _digest(payload),
        timeout_seconds=3,
    )

    assert destination.read_bytes() == payload
    assert _temporary_entries(tmp_path) == []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/file.zip",
        "ftp://example.test/file.zip",
        "https://user:secret@example.test/file.zip",
        "https:///missing-host.zip",
    ],
)
def test_pinned_download_rejects_non_https_or_credential_urls(
    url: str,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="credential-free HTTPS"):
        download.download_pinned_https(url, tmp_path / "artifact.zip", "0" * 64)


@pytest.mark.parametrize("digest", ["", "0" * 63, "g" * 64])
def test_pinned_download_rejects_malformed_expected_digest(
    digest: str,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="64 hexadecimal"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            tmp_path / "artifact.zip",
            digest,
        )


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("inf"), float("nan"), 601.0])
def test_pinned_download_rejects_unbounded_timeout(
    timeout: float,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="timeout is outside"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            tmp_path / "artifact.zip",
            "0" * 64,
            timeout_seconds=timeout,
        )


def test_pinned_download_rejects_non_https_final_redirect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"payload"
    _install_response(
        monkeypatch,
        _Response(payload, final_url="http://downgrade.example.test/file.zip"),
    )

    with pytest.raises(ValueError, match="credential-free HTTPS"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            tmp_path / "artifact.zip",
            _digest(payload),
        )

    assert not (tmp_path / "artifact.zip").exists()
    assert _temporary_entries(tmp_path) == []


def test_pinned_download_refuses_existing_destination(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "artifact.zip"
    destination.write_bytes(b"owner-data")

    with pytest.raises(FileExistsError, match="already exists"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            "0" * 64,
        )

    assert destination.read_bytes() == b"owner-data"


def test_pinned_download_refuses_destination_created_during_transfer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"downloaded"
    destination = tmp_path / "artifact.zip"
    _install_response(monkeypatch, _Response(payload))
    original_link = os.link

    def competing_link(source: Path, target: Path) -> None:
        Path(target).write_bytes(b"competitor")
        original_link(source, target)

    monkeypatch.setattr("scripts.ci.pinned_https_download.os.link", competing_link)

    with pytest.raises(FileExistsError):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            _digest(payload),
        )

    assert destination.read_bytes() == b"competitor"
    assert _temporary_entries(tmp_path) == []


def test_pinned_download_rejects_symlink_parent_when_supported(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable")

    with pytest.raises(ValueError, match="real directory"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            linked / "artifact.zip",
            "0" * 64,
        )


def test_pinned_download_checksum_mismatch_cleans_partial_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_response(monkeypatch, _Response(b"wrong-content"))
    destination = tmp_path / "artifact.zip"

    with pytest.raises(ValueError, match="checksum mismatch"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            _digest(b"expected-content"),
        )

    assert not destination.exists()
    assert _temporary_entries(tmp_path) == []


def test_pinned_download_empty_and_oversized_responses_do_not_publish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    destination = tmp_path / "artifact.zip"
    _install_response(monkeypatch, _Response(b""))
    with pytest.raises(ValueError, match="empty"):
        download.download_pinned_https(
            "https://example.test/empty.zip",
            destination,
            hashlib.sha256(b"").hexdigest(),
        )
    assert not destination.exists()
    assert _temporary_entries(tmp_path) == []

    monkeypatch.setattr(download, "_MAX_DOWNLOAD_BYTES", 4)
    _install_response(monkeypatch, _Response(b"12345"))
    with pytest.raises(ValueError, match="byte bound"):
        download.download_pinned_https(
            "https://example.test/large.zip",
            destination,
            _digest(b"12345"),
        )
    assert not destination.exists()
    assert _temporary_entries(tmp_path) == []


def test_pinned_download_transport_failure_does_not_publish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def fail_urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        raise urllib.error.URLError("simulated transport failure")

    monkeypatch.setattr("scripts.ci.pinned_https_download.urllib.request.urlopen", fail_urlopen)
    destination = tmp_path / "artifact.zip"

    with pytest.raises(urllib.error.URLError):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            "0" * 64,
        )

    assert not destination.exists()
    assert _temporary_entries(tmp_path) == []


def test_enterprise_bootstrap_uses_repository_python_downloader_and_keeps_pins() -> None:
    text = PREPARE.read_text(encoding="utf-8")

    assert "Invoke-WebRequest" not in text
    assert 'Join-Path $PSScriptRoot "pinned_https_download.py"' in text
    assert "& python -S $downloadHelper" in text
    assert text.count("Invoke-PinnedDownload `") == 2
    assert (
        '$NodeArchiveSha256 = "C95D8A7E1C99E669CC08C9F1176E068C1F50847C37908FCB8C35B62482366511"'
        in text
    )
    assert (
        '$ApacheArchiveSha256 = "EAC38A9F8D21B6BA0817CD1576A3D291CC771AFD3C6A210D120BDEA6F4AA4AEB"'
        in text
    )
    assert "Get-FileHash -Algorithm SHA256" in text
