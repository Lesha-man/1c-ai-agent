from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import ssl
import stat
import urllib.error
import urllib.request
from math import isfinite
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic, sleep
from typing import Protocol, Self, cast
from urllib.parse import urlsplit

_CHUNK_BYTES = 1024 * 1024
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_MAX_TIMEOUT_SECONDS = 600.0
_MAX_TRANSPORT_ATTEMPTS = 6
_MAX_OPEN_ATTEMPT_SECONDS = 20.0
_TRANSPORT_RETRY_DELAY_SECONDS = 0.5
_USER_AGENT = "onec-ai-agent-enterprise-bootstrap"
_TRANSIENT_URLERROR_REASONS = (
    TimeoutError,
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionRefusedError,
)


class _DownloadResponse(Protocol):
    def __enter__(self) -> Self: ...

    def __exit__(self, *_args: object) -> object: ...

    def read(self, size: int) -> bytes: ...

    def geturl(self) -> str: ...


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download one repository-pinned HTTPS artifact.")
    parser.add_argument("--url", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    return parser


def _normalized_sha256(value: str) -> str:
    digest = value.strip().lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("expected SHA-256 must contain exactly 64 hexadecimal characters")
    return digest


def _require_https(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("pinned download URL must be credential-free HTTPS")


def _require_safe_destination(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError("pinned download destination already exists")
    parent = path.parent
    try:
        info = parent.lstat()
    except OSError as exc:
        raise ValueError("pinned download destination parent is unavailable") from exc
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attributes = getattr(info, "st_file_attributes", 0)
    if not stat.S_ISDIR(info.st_mode) or parent.is_symlink() or attributes & reparse:
        raise ValueError("pinned download destination parent must be a real directory")


def _remaining_seconds(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("pinned download exceeded timeout")
    return remaining


def _is_transient_url_error(exc: urllib.error.URLError) -> bool:
    return isinstance(exc.reason, _TRANSIENT_URLERROR_REASONS)


def _open_with_transport_retry(
    request: urllib.request.Request,
    context: ssl.SSLContext,
    *,
    deadline: float,
) -> _DownloadResponse:
    for attempt in range(_MAX_TRANSPORT_ATTEMPTS):
        remaining = _remaining_seconds(deadline)
        open_timeout = min(remaining, _MAX_OPEN_ATTEMPT_SECONDS)
        try:
            return cast(
                _DownloadResponse,
                urllib.request.urlopen(request, timeout=open_timeout, context=context),
            )
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError as exc:
            if not _is_transient_url_error(exc) or attempt + 1 >= _MAX_TRANSPORT_ATTEMPTS:
                raise
            delay = min(_TRANSPORT_RETRY_DELAY_SECONDS, _remaining_seconds(deadline))
            sleep(delay)
    raise AssertionError("unreachable transport retry state")


def _read_with_deadline(
    response: _DownloadResponse,
    size: int,
    *,
    deadline: float,
) -> bytes:
    result: Queue[bytes | Exception] = Queue(maxsize=1)

    def read_once() -> None:
        try:
            result.put(response.read(size))
        except Exception as exc:  # noqa: BLE001 - forward worker read failures to the caller.
            result.put(exc)

    worker = Thread(target=read_once, name="pinned-https-read", daemon=True)
    worker.start()
    try:
        value = result.get(timeout=_remaining_seconds(deadline))
    except Empty as exc:
        raise TimeoutError("pinned download exceeded timeout") from exc
    if isinstance(value, Exception):
        raise value
    return value


def download_pinned_https(
    url: str,
    destination: Path,
    expected_sha256: str,
    *,
    timeout_seconds: float = 120.0,
) -> None:
    _require_https(url)
    expected = _normalized_sha256(expected_sha256)
    if (
        not isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or timeout_seconds > _MAX_TIMEOUT_SECONDS
    ):
        raise ValueError("pinned download timeout is outside the repository bound")
    deadline = monotonic() + timeout_seconds
    _require_safe_destination(destination)

    temporary = destination.parent / f".{destination.name}.{secrets.token_hex(8)}.tmp"
    temporary_created = False
    digest = hashlib.sha256()
    total = 0
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    context = ssl.create_default_context()
    try:
        with _open_with_transport_retry(
            request,
            context,
            deadline=deadline,
        ) as response:
            _remaining_seconds(deadline)
            _require_https(response.geturl())
            with temporary.open("xb") as stream:
                temporary_created = True
                while True:
                    chunk = _read_with_deadline(response, _CHUNK_BYTES, deadline=deadline)
                    _remaining_seconds(deadline)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_DOWNLOAD_BYTES:
                        raise ValueError("pinned download exceeds the repository byte bound")
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
        _remaining_seconds(deadline)
        if total == 0:
            raise ValueError("pinned download is empty")
        if digest.hexdigest() != expected:
            raise ValueError("pinned download checksum mismatch")
        _require_safe_destination(destination)
        _remaining_seconds(deadline)
        os.link(temporary, destination)
    finally:
        if temporary_created:
            temporary.unlink(missing_ok=True)


def main() -> int:
    args = _parser().parse_args()
    download_pinned_https(
        args.url,
        args.destination,
        args.sha256,
        timeout_seconds=args.timeout_seconds,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
