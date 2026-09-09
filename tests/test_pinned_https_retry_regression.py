from __future__ import annotations

import hashlib
import io
import urllib.error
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
        return "https://example.test/artifact.zip"


def test_transient_connect_failures_retry_with_per_attempt_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"eventual-success"
    timeouts: list[float] = []
    attempts = 0

    def fake_urlopen(*_args: Any, **kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        timeouts.append(float(kwargs["timeout"]))
        if attempts < 3:
            raise urllib.error.URLError(TimeoutError("simulated connect timeout"))
        return _Response(payload)

    monkeypatch.setattr(
        "scripts.ci.pinned_https_download.urllib.request.urlopen",
        fake_urlopen,
    )
    monkeypatch.setattr(download, "_TRANSPORT_RETRY_DELAY_SECONDS", 0.0)

    destination = tmp_path / "artifact.zip"
    download.download_pinned_https(
        "https://example.test/artifact.zip",
        destination,
        hashlib.sha256(payload).hexdigest(),
        timeout_seconds=90.0,
    )

    assert attempts == 3
    assert destination.read_bytes() == payload
    assert all(timeout <= download._MAX_OPEN_ATTEMPT_SECONDS for timeout in timeouts)


def test_non_transient_url_error_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = 0

    def fake_urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError("permanent failure")

    monkeypatch.setattr(
        "scripts.ci.pinned_https_download.urllib.request.urlopen",
        fake_urlopen,
    )
    monkeypatch.setattr(download, "_TRANSPORT_RETRY_DELAY_SECONDS", 0.0)

    with pytest.raises(urllib.error.URLError):
        download.download_pinned_https(
            "https://example.test/artifact.zip",
            tmp_path / "artifact.zip",
            "0" * 64,
            timeout_seconds=90.0,
        )

    assert attempts == 1
