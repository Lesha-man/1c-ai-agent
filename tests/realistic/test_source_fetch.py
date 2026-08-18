from __future__ import annotations

import hashlib
import stat
import zipfile
from pathlib import Path

import pytest

from tests.realistic.source_fetch import (
    RealisticSourceFetchError,
    extract_sanitized_source_archive,
    extract_source_archive,
    source_archive_url,
)

REVISION = "ed18d14397db05526453acdbfcdc661359c4eb97"
_REPLACEMENT = b"1c-ai-agent sanitized legacy BinaryData template; executable bytes removed.\n"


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


def test_sanitized_extraction_keeps_metadata_and_replaces_attested_binary(
    tmp_path: Path,
) -> None:
    archive = _sanitization_fixture(tmp_path, binary=b"legacy-binary")
    destination = tmp_path / "source"

    extract_sanitized_source_archive(
        archive,
        destination,
        source_subdir="src",
        replaced_source_blobs={
            "Templates/DynamicWrapperX64/Ext/Template.bin": (
                _blob_sha(b"legacy-binary"),
                _blob_sha(_REPLACEMENT),
            )
        },
        replacement_payload=_REPLACEMENT,
    )

    assert (destination / "src" / "Configuration.xml").is_file()
    assert (
        destination / "src" / "Templates" / "DynamicWrapperX64.xml"
    ).read_bytes() == b"<Template/>"
    assert (
        destination / "src" / "Templates" / "DynamicWrapperX64" / "Ext" / "Template.bin"
    ).read_bytes() == _REPLACEMENT


def test_sanitized_extraction_rejects_tampered_upstream_blob(tmp_path: Path) -> None:
    archive = _sanitization_fixture(tmp_path, binary=b"tampered")

    with pytest.raises(RealisticSourceFetchError, match="blob disagrees"):
        extract_sanitized_source_archive(
            archive,
            tmp_path / "source",
            source_subdir="src",
            replaced_source_blobs={
                "Templates/DynamicWrapperX64/Ext/Template.bin": (
                    _blob_sha(b"legacy-binary"),
                    _blob_sha(_REPLACEMENT),
                )
            },
            replacement_payload=_REPLACEMENT,
        )

    assert not (tmp_path / "source").exists()


def test_sanitized_extraction_rejects_missing_replacement_member(tmp_path: Path) -> None:
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as source_zip:
        source_zip.writestr("source-pinned/src/Configuration.xml", b"<Configuration/>")

    with pytest.raises(RealisticSourceFetchError, match="members disagree"):
        extract_sanitized_source_archive(
            archive,
            tmp_path / "source",
            source_subdir="src",
            replaced_source_blobs={
                "Templates/DynamicWrapperX64/Ext/Template.bin": (
                    _blob_sha(b"legacy-binary"),
                    _blob_sha(_REPLACEMENT),
                )
            },
            replacement_payload=_REPLACEMENT,
        )


def test_sanitized_extraction_rejects_manifest_payload_mismatch(tmp_path: Path) -> None:
    archive = _sanitization_fixture(tmp_path, binary=b"legacy-binary")

    with pytest.raises(RealisticSourceFetchError, match="payload disagrees"):
        extract_sanitized_source_archive(
            archive,
            tmp_path / "source",
            source_subdir="src",
            replaced_source_blobs={
                "Templates/DynamicWrapperX64/Ext/Template.bin": (
                    _blob_sha(b"legacy-binary"),
                    "1" * 40,
                )
            },
            replacement_payload=_REPLACEMENT,
        )


def test_sanitized_extraction_rejects_casefold_replacement_collision(
    tmp_path: Path,
) -> None:
    archive = _sanitization_fixture(tmp_path, binary=b"legacy-binary")
    payload = b"sanitized\n"
    replacement = _blob_sha(payload)

    with pytest.raises(RealisticSourceFetchError, match="case-insensitively"):
        extract_sanitized_source_archive(
            archive,
            tmp_path / "source",
            source_subdir="src",
            replaced_source_blobs={
                "Templates/DynamicWrapperX64/Ext/Template.bin": (
                    _blob_sha(b"legacy-binary"),
                    replacement,
                ),
                "templates/dynamicwrapperx64/ext/template.bin": (
                    _blob_sha(b"legacy-binary"),
                    replacement,
                ),
            },
            replacement_payload=payload,
        )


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


def _sanitization_fixture(tmp_path: Path, *, binary: bytes) -> Path:
    archive = tmp_path / "sanitized.zip"
    with zipfile.ZipFile(archive, "w") as source_zip:
        source_zip.writestr("source-pinned/src/Configuration.xml", b"<Configuration/>")
        source_zip.writestr("source-pinned/src/Templates/DynamicWrapperX64.xml", b"<Template/>")
        source_zip.writestr(
            "source-pinned/src/Templates/DynamicWrapperX64/Ext/Template.bin", binary
        )
    return archive


def _blob_sha(data: bytes) -> str:
    header = b"blob " + str(len(data)).encode("ascii") + b"\x00"
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def _clear_utf8_flags(archive: Path) -> None:
    data = bytearray(archive.read_bytes())
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        header = data.find(signature)
        assert header >= 0
        start = header + flag_offset
        flags = int.from_bytes(data[start : start + 2], "little") & ~0x0800
        data[start : start + 2] = flags.to_bytes(2, "little")
    archive.write_bytes(data)


def test_sanitized_extraction_applies_attested_text_replacement(tmp_path: Path) -> None:
    archive = _sanitization_fixture(tmp_path, binary=b"legacy-binary")
    before = "Процедура ВыполнитьКоманду() Экспорт"
    after = "Процедура ВыполнитьКомандуСанитизированную() Экспорт"
    module = b"\xef\xbb\xbf" + (before + "\r\nКонецПроцедуры\r\n").encode("utf-8")
    with zipfile.ZipFile(archive, "a") as source_zip:
        source_zip.writestr("source-pinned/src/Modules/ObjectModule.bsl", module)

    destination = tmp_path / "source"
    extract_sanitized_source_archive(
        archive,
        destination,
        source_subdir="src",
        replaced_source_blobs={
            "Templates/DynamicWrapperX64/Ext/Template.bin": (
                _blob_sha(b"legacy-binary"),
                _blob_sha(_REPLACEMENT),
            )
        },
        replacement_payload=_REPLACEMENT,
        text_replacements={
            "Modules/ObjectModule.bsl": (_blob_sha(module), before, after),
        },
    )

    materialized = (destination / "src" / "Modules" / "ObjectModule.bsl").read_bytes()
    assert materialized.startswith(b"\xef\xbb\xbf")
    assert materialized.count(after.encode("utf-8")) == 1
    assert before.encode("utf-8") not in materialized
    assert b"\r\n" in materialized


def test_sanitized_extraction_rejects_ambiguous_text_seed(tmp_path: Path) -> None:
    archive = _sanitization_fixture(tmp_path, binary=b"legacy-binary")
    before = "Процедура ВыполнитьКоманду() Экспорт"
    after = "Процедура ВыполнитьКомандуСанитизированную() Экспорт"
    module = (before + "\n" + before + "\n").encode("utf-8")
    with zipfile.ZipFile(archive, "a") as source_zip:
        source_zip.writestr("source-pinned/src/Modules/ObjectModule.bsl", module)

    with pytest.raises(RealisticSourceFetchError, match="seed is ambiguous"):
        extract_sanitized_source_archive(
            archive,
            tmp_path / "source",
            source_subdir="src",
            replaced_source_blobs={
                "Templates/DynamicWrapperX64/Ext/Template.bin": (
                    _blob_sha(b"legacy-binary"),
                    _blob_sha(_REPLACEMENT),
                )
            },
            replacement_payload=_REPLACEMENT,
            text_replacements={
                "Modules/ObjectModule.bsl": (_blob_sha(module), before, after),
            },
        )
