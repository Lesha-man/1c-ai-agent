from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import cast

import pytest

from tests.realistic import provenance
from tests.realistic.pack import RealisticPackError, load_tasks
from tests.realistic.provenance import (
    attest_source_checkout,
    git_blob_sha,
    git_tree_sha,
    validate_sanitization_manifest,
)

_REPLACEMENT = b"1c-ai-agent sanitized legacy BinaryData template; executable bytes removed.\n"


def _source_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "upstream"
    source = checkout / "src"
    source.mkdir(parents=True)
    (checkout / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    contents: dict[str, list[str]] = {}
    for task in load_tasks():
        target = cast(str, task["target_path"])
        mutation = cast(dict[str, object], task["mutation"])
        contents.setdefault(target, []).append(cast(str, mutation["before"]))
    for relative, needles in contents.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(needles) + "\n"
        if relative == "Configuration.xml":
            body = "<Configuration><Name>Gitter</Name>\n" + body + "</Configuration>\n"
        path.write_text(body, encoding="utf-8")
    return checkout


def _attestation_manifest(checkout: Path) -> dict[str, object]:
    return {
        "source": {
            "source_tree": git_tree_sha(checkout / "src"),
            "license_blob": git_blob_sha(checkout / "LICENSE"),
            "license_path": "LICENSE",
        }
    }


def test_git_tree_sha_matches_git_object_fixture(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "d").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"hello\n")
    (root / "d" / "b.txt").write_bytes(b"world\n")

    assert git_tree_sha(root) == "5b0cbd7da55124c8853654833fd9905a8836616d"


def test_git_tree_sha_reconstructs_replaced_blob_identity(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    target = root / "Templates" / "DynamicWrapperX64" / "Ext" / "Template.bin"
    target.parent.mkdir(parents=True)
    (root / "Configuration.xml").write_bytes(b"<Configuration/>")
    (root / "Templates" / "DynamicWrapperX64.xml").write_bytes(b"<Template/>")
    target.write_bytes(_REPLACEMENT)

    assert (
        git_tree_sha(
            root,
            blob_overrides=(
                (
                    "Templates/DynamicWrapperX64/Ext/Template.bin",
                    "cd908484fe833ef7489aa04f66721bafde70ba6d",
                ),
            ),
        )
        == "2ac59a9461961f871acb27a2699a46f99cfde956"
    )


def test_git_tree_sha_rejects_duplicate_blob_override(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()

    with pytest.raises(RealisticPackError, match="must be unique"):
        git_tree_sha(
            root,
            blob_overrides=(
                ("blocked.bin", "1" * 40),
                ("blocked.bin", "2" * 40),
            ),
        )


def test_git_tree_sha_rejects_missing_blob_override(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()

    with pytest.raises(RealisticPackError, match="override path is missing"):
        git_tree_sha(root, blob_overrides=(("missing.bin", "1" * 40),))


def test_sanitization_manifest_rejects_unexpected_schema_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        provenance,
        "load_manifest",
        lambda: {
            "source": {
                "sanitization": {
                    "replacement_payload": "sanitized\n",
                    "replaced_source_blobs": {
                        "Templates/Binary/Ext/Template.bin": {
                            "upstream_blob": "1" * 40,
                            "replacement_blob": "2" * 40,
                        }
                    },
                    "reason": "test",
                    "unexpected": True,
                }
            }
        },
    )

    with pytest.raises(RealisticPackError, match="must contain only"):
        validate_sanitization_manifest()


def test_attest_source_checkout_binds_source_tree_and_license_blob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    manifest = _attestation_manifest(checkout)
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)

    source = attest_source_checkout(checkout)

    assert source == (checkout / "src").resolve()


def test_attest_source_checkout_accepts_declared_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    source = checkout / "src"
    target = source / "Templates" / "DynamicWrapperX64" / "Ext" / "Template.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"legacy-binary")
    upstream_tree = git_tree_sha(source)
    upstream_blob = git_blob_sha(target)
    target.write_bytes(_REPLACEMENT)
    replacement_blob = git_blob_sha(target)
    manifest = {
        "source": {
            "source_tree": upstream_tree,
            "license_blob": git_blob_sha(checkout / "LICENSE"),
            "license_path": "LICENSE",
            "sanitization": {
                "replacement_payload": _REPLACEMENT.decode("ascii"),
                "replaced_source_blobs": {
                    "Templates/DynamicWrapperX64/Ext/Template.bin": {
                        "upstream_blob": upstream_blob,
                        "replacement_blob": replacement_blob,
                    }
                },
                "text_replacements": {},
                "reason": "test replacement",
            },
        }
    }
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)

    assert attest_source_checkout(checkout) == source.resolve()


def test_attest_source_checkout_rejects_replacement_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    source = checkout / "src"
    target = source / "Templates" / "DynamicWrapperX64" / "Ext" / "Template.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"legacy-binary")
    upstream_tree = git_tree_sha(source)
    upstream_blob = git_blob_sha(target)
    replacement_blob = git_blob_sha_bytes(_REPLACEMENT)
    target.write_bytes(b"tampered-replacement")
    manifest = {
        "source": {
            "source_tree": upstream_tree,
            "license_blob": git_blob_sha(checkout / "LICENSE"),
            "license_path": "LICENSE",
            "sanitization": {
                "replacement_payload": _REPLACEMENT.decode("ascii"),
                "replaced_source_blobs": {
                    "Templates/DynamicWrapperX64/Ext/Template.bin": {
                        "upstream_blob": upstream_blob,
                        "replacement_blob": replacement_blob,
                    }
                },
                "text_replacements": {},
                "reason": "test replacement",
            },
        }
    }
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)

    with pytest.raises(RealisticPackError, match="replacement disagrees"):
        attest_source_checkout(checkout)


def test_attest_source_checkout_rejects_source_tree_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    manifest = _attestation_manifest(checkout)
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)
    target = checkout / "src" / "Configuration.xml"
    target.write_text(target.read_text(encoding="utf-8") + "<!-- tampered -->\n", encoding="utf-8")

    with pytest.raises(RealisticPackError, match="subtree"):
        attest_source_checkout(checkout)


def test_attest_source_checkout_rejects_license_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    manifest = _attestation_manifest(checkout)
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)
    (checkout / "LICENSE").write_text("MIT License\nchanged\n", encoding="utf-8")

    with pytest.raises(RealisticPackError, match="license"):
        attest_source_checkout(checkout)


def git_blob_sha_bytes(data: bytes) -> str:
    header = b"blob " + str(len(data)).encode("ascii") + b"\x00"
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def test_realistic_manifest_sanitization_is_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = json.loads(
        (Path(__file__).with_name("data") / "manifest.json").read_text(encoding="utf-8")
    )
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)
    validate_sanitization_manifest()


def test_attest_source_checkout_reconstructs_text_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    source = checkout / "src"
    binary = source / "Templates" / "DynamicWrapperX64" / "Ext" / "Template.bin"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"legacy-binary")
    module = source / "Modules" / "ObjectModule.bsl"
    module.parent.mkdir(parents=True)
    before = "Процедура ВыполнитьКоманду() Экспорт"
    after = "Процедура ВыполнитьКомандуСанитизированную() Экспорт"
    original_module = b"\xef\xbb\xbf" + (before + "\r\nКонецПроцедуры\r\n").encode("utf-8")
    module.write_bytes(original_module)
    upstream_tree = git_tree_sha(source)
    upstream_binary = git_blob_sha(binary)
    upstream_module = git_blob_sha(module)

    binary.write_bytes(_REPLACEMENT)
    module.write_bytes(original_module.replace(before.encode("utf-8"), after.encode("utf-8"), 1))
    manifest = {
        "source": {
            "source_tree": upstream_tree,
            "license_blob": git_blob_sha(checkout / "LICENSE"),
            "license_path": "LICENSE",
            "sanitization": {
                "replacement_payload": _REPLACEMENT.decode("ascii"),
                "replaced_source_blobs": {
                    "Templates/DynamicWrapperX64/Ext/Template.bin": {
                        "upstream_blob": upstream_binary,
                        "replacement_blob": git_blob_sha_bytes(_REPLACEMENT),
                    }
                },
                "text_replacements": {
                    "Modules/ObjectModule.bsl": {
                        "upstream_blob": upstream_module,
                        "before": before,
                        "after": after,
                    }
                },
                "reason": "test source compatibility sanitization",
            },
        }
    }
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)

    assert attest_source_checkout(checkout) == source.resolve()

    module.write_bytes(module.read_bytes() + b"// unrelated drift\r\n")
    with pytest.raises(RealisticPackError, match="unrelated drift"):
        attest_source_checkout(checkout)
