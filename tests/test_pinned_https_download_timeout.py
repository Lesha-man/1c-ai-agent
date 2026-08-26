from __future__ import annotations

import hashlib
import io
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any, Self

import pytest

from scripts.ci import pinned_https_download as download


class _AdvancingResponse:
    def __init__(self, payload: bytes, clock: list[float]) -> None:
        self._stream = io.BytesIO(payload)
        self._clock = clock

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        self._clock[0] += 2.0
        return self._stream.read(size)

    def geturl(self) -> str:
        return "https://example.test/file.zip"


class _BlockingResponse:
    def __init__(self) -> None:
        self._release = Event()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self._release.set()
        return None

    def read(self, _size: int) -> bytes:
        self._release.wait(timeout=2.0)
        return b"late-response"

    def geturl(self) -> str:
        return "https://example.test/file.zip"


def test_stream_timeout_cleans_temporary_state_before_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"late-response"
    clock = [0.0]
    response = _AdvancingResponse(payload, clock)

    def urlopen(*_args: Any, **_kwargs: Any) -> _AdvancingResponse:
        return response

    monkeypatch.setattr(download, "monotonic", lambda: clock[0])
    monkeypatch.setattr("scripts.ci.pinned_https_download.urllib.request.urlopen", urlopen)
    destination = tmp_path / "artifact.zip"

    with pytest.raises(TimeoutError, match="exceeded timeout"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            hashlib.sha256(payload).hexdigest(),
            timeout_seconds=1.0,
        )

    assert not destination.exists()
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []


def test_blocking_stream_read_is_interrupted_by_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    response = _BlockingResponse()

    def urlopen(*_args: Any, **_kwargs: Any) -> _BlockingResponse:
        return response

    monkeypatch.setattr("scripts.ci.pinned_https_download.urllib.request.urlopen", urlopen)
    destination = tmp_path / "artifact.zip"
    started = monotonic()

    with pytest.raises(TimeoutError, match="exceeded timeout"):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            hashlib.sha256(b"late-response").hexdigest(),
            timeout_seconds=0.05,
        )

    assert monotonic() - started < 1.0
    assert not destination.exists()
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []
