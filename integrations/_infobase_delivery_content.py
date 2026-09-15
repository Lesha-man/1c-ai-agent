from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from integrations._infobase_delivery_state import InfobaseDeliveryError, fingerprint_json
from integrations.infobase_intake import PreparedInfobaseCapture

_CONFIG_DUMP_INFO = "configdumpinfo.xml"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_ENTRIES = 100_000
_MAX_BYTES = 4 * 1024 * 1024 * 1024
_HASH_CHUNK = 1024 * 1024


@dataclass(frozen=True, slots=True)
class DeliveryCaptureIdentity:
    capture_fingerprint: str
    content_fingerprint: str


def capture_content_fingerprint(capture: PreparedInfobaseCapture) -> str:
    return configuration_content_fingerprint(
        capture.destination_identity,
        source_content_fingerprint(capture.base_source_root),
        tuple(
            (
                item.name,
                source_content_fingerprint(item.source_root),
                item.active,
                item.safe_mode,
            )
            for item in capture.extensions
        ),
    )


def configuration_content_fingerprint(
    destination_identity: str,
    base_content_fingerprint: str,
    extensions: tuple[tuple[str, str, bool, bool], ...],
) -> str:
    ordered = sorted(extensions, key=lambda item: (item[0].casefold(), item[0]))
    return fingerprint_json(
        {
            "destination_identity": destination_identity,
            "base_content_fingerprint": base_content_fingerprint,
            "extensions": [
                {
                    "name": name,
                    "content_fingerprint": content_fingerprint,
                    "active": active,
                    "safe_mode": safe_mode,
                }
                for name, content_fingerprint, active, safe_mode in ordered
            ],
        }
    )


def source_content_fingerprint(root: Path) -> str:
    """Fingerprint 1C source content while excluding Designer dump metadata only."""

    source = Path(os.path.realpath(os.path.abspath(root)))
    if not _real_directory(source):
        raise InfobaseDeliveryError("delivery source root is unavailable or unsafe")

    records: list[str] = []
    entries_seen = 0
    bytes_seen = 0
    pending = [source]
    while pending:
        directory = pending.pop()
        try:
            entries = sorted(
                os.scandir(directory),
                key=lambda item: (item.name.casefold(), item.name),
            )
        except OSError as exc:
            raise InfobaseDeliveryError("delivery source tree cannot be read") from exc
        for entry in entries:
            entries_seen += 1
            if entries_seen > _MAX_ENTRIES:
                raise InfobaseDeliveryError("delivery source tree exceeds entry limit")
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise InfobaseDeliveryError("delivery source entry cannot be read") from exc
            path = Path(entry.path)
            relative = path.relative_to(source).as_posix()
            if _link_like(info):
                raise InfobaseDeliveryError("delivery source tree contains a link/reparse point")
            if stat.S_ISDIR(info.st_mode):
                records.append(f"D|{relative}")
                pending.append(path)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise InfobaseDeliveryError("delivery source tree contains a non-file entry")
            if relative.casefold() == _CONFIG_DUMP_INFO:
                continue

            digest = hashlib.sha256()
            length = 0
            try:
                with path.open("rb") as stream:
                    while chunk := stream.read(_HASH_CHUNK):
                        length += len(chunk)
                        bytes_seen += len(chunk)
                        if bytes_seen > _MAX_BYTES:
                            raise InfobaseDeliveryError(
                                "delivery source tree exceeds fingerprint byte limit"
                            )
                        digest.update(chunk)
            except InfobaseDeliveryError:
                raise
            except OSError as exc:
                raise InfobaseDeliveryError("delivery source file cannot be read") from exc
            if length != info.st_size:
                raise InfobaseDeliveryError(
                    "delivery source file changed during fingerprinting"
                )
            records.append(f"F|{relative}|{length}|{digest.hexdigest()}")

    payload = "\n".join(sorted(records)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


__all__ = [
    "DeliveryCaptureIdentity",
    "capture_content_fingerprint",
    "configuration_content_fingerprint",
    "source_content_fingerprint",
]
