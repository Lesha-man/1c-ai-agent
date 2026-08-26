from __future__ import annotations

import hashlib
import io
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


def test_temp_name_collision_does_not_delete_preexisting_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"repository-pinned-payload"
    destination = tmp_path / "artifact.zip"
    temporary = tmp_path / ".artifact.zip.fixed.tmp"
    temporary.write_bytes(b"foreign-owned")

    def fake_token_hex(_nbytes: int | None = None) -> str:
        return "fixed"

    def fake_urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        return _Response(payload)

    monkeypatch.setattr(
        "scripts.ci.pinned_https_download.secrets.token_hex",
        fake_token_hex,
    )
    monkeypatch.setattr(
        "scripts.ci.pinned_https_download.urllib.request.urlopen",
        fake_urlopen,
    )

    with pytest.raises(FileExistsError):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            hashlib.sha256(payload).hexdigest(),
            timeout_seconds=3.0,
        )

    assert temporary.read_bytes() == b"foreign-owned"
    assert not destination.exists()
