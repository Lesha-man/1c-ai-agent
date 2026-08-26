from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import ssl
import stat
import urllib.request
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

_CHUNK_BYTES = 1024 * 1024
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_MAX_TIMEOUT_SECONDS = 600.0
_USER_AGENT = "onec-ai-agent-enterprise-bootstrap"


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
    _require_safe_destination(destination)

    temporary = destination.parent / f".{destination.name}.{secrets.token_hex(8)}.tmp"
    digest = hashlib.sha256()
    total = 0
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds, context=context) as response:
            _require_https(response.geturl())
            with temporary.open("xb") as stream:
                while True:
                    chunk = response.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_DOWNLOAD_BYTES:
                        raise ValueError("pinned download exceeds the repository byte bound")
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
        if total == 0:
            raise ValueError("pinned download is empty")
        if digest.hexdigest() != expected:
            raise ValueError("pinned download checksum mismatch")
        _require_safe_destination(destination)
        os.link(temporary, destination)
    finally:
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
