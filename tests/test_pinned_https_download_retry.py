from __future__ import annotations

import hashlib
import io
import ssl
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from scripts.ci import pinned_https_download as download


class _Response:
    def __init__(self, payload: bytes) -> None:
        self._stream = io.BytesIO(payload)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        return self._stream.read(size)

    def geturl(self) -> str:
        return "https://example.test/file.zip"


def test_pinned_download_retries_one_transient_open_inside_original_timeout_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"repository-pinned-retry"
    attempts = 0

    def urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError(TimeoutError("simulated connect timeout"))
        return _Response(payload)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(download, "sleep", lambda _seconds: None)
    destination = tmp_path / "artifact.zip"

    download.download_pinned_https(
        "https://example.test/file.zip",
        destination,
        hashlib.sha256(payload).hexdigest(),
        timeout_seconds=3.0,
    )

    assert attempts == 2
    assert destination.read_bytes() == payload
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []


def test_pinned_download_does_not_retry_http_status_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = 0

    def urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(
            "https://example.test/file.zip",
            503,
            "service unavailable",
            hdrs=Message(),
            fp=None,
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    destination = tmp_path / "artifact.zip"

    with pytest.raises(urllib.error.HTTPError):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            "0" * 64,
            timeout_seconds=3.0,
        )

    assert attempts == 1
    assert not destination.exists()
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []


def test_pinned_download_does_not_retry_tls_certificate_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = 0

    def urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError(
            ssl.SSLCertVerificationError(1, "simulated certificate verification failure")
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    destination = tmp_path / "artifact.zip"

    with pytest.raises(urllib.error.URLError):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            "0" * 64,
            timeout_seconds=3.0,
        )

    assert attempts == 1
    assert not destination.exists()
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []
