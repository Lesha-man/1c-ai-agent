from __future__ import annotations

import errno
from pathlib import Path
from typing import cast

import pytest

from tests.realistic import provenance
from tests.realistic.pack import RealisticPackError, load_tasks
from tests.realistic.provenance import attest_source_checkout, git_blob_sha, git_tree_sha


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


def test_git_blob_sha_retries_windows_einval_with_extended_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "Template.bin"
    target.write_bytes(b"payload")
    expected = git_blob_sha(target)
    seen: list[str] = []

    def read_bytes(path: Path) -> bytes:
        text = str(path)
        seen.append(text)
        if text.startswith("\\\\?\\"):
            return b"payload"
        raise OSError(errno.EINVAL, "invalid argument")

    monkeypatch.setattr(provenance, "_WINDOWS", True)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    assert git_blob_sha(target) == expected
    assert len(seen) == 2
    assert seen[1].startswith("\\\\?\\")


def test_git_blob_sha_does_not_retry_other_windows_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "Template.bin"
    fallback_called = False

    def read_bytes(path: Path) -> bytes:
        nonlocal fallback_called
        if str(path).startswith("\\\\?\\"):
            fallback_called = True
        raise OSError(errno.EACCES, "access denied")

    monkeypatch.setattr(provenance, "_WINDOWS", True)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    with pytest.raises(RealisticPackError, match="cannot hash realistic source file") as caught:
        git_blob_sha(target)

    assert not fallback_called
    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.__cause__.errno == errno.EACCES


def test_attest_source_checkout_binds_source_tree_and_license_blob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _source_checkout(tmp_path)
    manifest = _attestation_manifest(checkout)
    monkeypatch.setattr(provenance, "load_manifest", lambda: manifest)

    source = attest_source_checkout(checkout)

    assert source == (checkout / "src").resolve()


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
