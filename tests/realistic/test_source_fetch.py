from __future__ import annotations

import stat
import zipfile
from pathlib import Path

import pytest

from tests.realistic.source_fetch import (
    RealisticSourceFetchError,
    extract_source_archive,
    source_archive_url,
)

REVISION = "ed18d14397db05526453acdbfcdc661359c4eb97"


def test_source_archive_url_requires_exact_commit() -> None:
    assert source_archive_url("Stepa86/1C-Gitter", REVISION) == (
        "https://codeload.github.com/Stepa86/1C-Gitter/zip/" + REVISION
    )
    with pytest.raises(RealisticSourceFetchError, match="commit SHA"):
        source_archive_url("Stepa86/1C-Gitter", "main")


def test_extract_source_archive_preserves_unflagged_utf8_paths(tmp_path: Path) -> None:
    archive = tmp_path / "source.zip"
    member = "1C-Gitter-pinned/src/DataProcessors/Обработка/Ext/Template.bin"
    with zipfile.ZipFile(archive, "w") as source_zip:
        source_zip.writestr(member, b"\x00\x01pinned")
    _clear_utf8_flags(archive)

    with zipfile.ZipFile(archive) as legacy_zip:
        assert legacy_zip.namelist()[0] != member

    destination = tmp_path / "source"
    extract_source_archive(archive, destination)

    assert (
        destination / "src" / "DataProcessors" / "Обработка" / "Ext" / "Template.bin"
    ).read_bytes() == b"\x00\x01pinned"


def test_extract_source_archive_rejects_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as source_zip:
        source_zip.writestr("1C-Gitter-pinned/../escape.txt", b"escape")

    with pytest.raises(RealisticSourceFetchError, match="unsafe path"):
        extract_source_archive(archive, tmp_path / "source")
    assert not (tmp_path / "escape.txt").exists()


def test_extract_source_archive_rejects_symlinks(tmp_path: Path) -> None:
    archive = tmp_path / "source.zip"
    link = zipfile.ZipInfo("1C-Gitter-pinned/src/link")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as source_zip:
        source_zip.writestr(link, "target")

    with pytest.raises(RealisticSourceFetchError, match="symbolic link"):
        extract_source_archive(archive, tmp_path / "source")


def _clear_utf8_flags(archive: Path) -> None:
    data = bytearray(archive.read_bytes())
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        header = data.find(signature)
        assert header >= 0
        start = header + flag_offset
        flags = int.from_bytes(data[start : start + 2], "little") & ~0x0800
        data[start : start + 2] = flags.to_bytes(2, "little")
    archive.write_bytes(data)
