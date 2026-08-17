from __future__ import annotations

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


def test_git_tree_sha_reconstructs_omitted_git_entries(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    templates = root / "Templates"
    templates.mkdir(parents=True)
    (root / "Configuration.xml").write_bytes(b"<Configuration/>")

    assert git_tree_sha(
        root,
        virtual_entries=(
            (
                "Templates/DynamicWrapperX64.xml",
                "100644",
                "1577cc4ba0090e44b2df0290e1c7791cdbf39d1c",
            ),
            (
                "Templates/DynamicWrapperX64",
                "40000",
                "08207fe7591ea2ae061d58809dcb31b6bdabe86e",
            ),
        ),
    ) == _expected_overlay_tree(root)


def test_git_tree_sha_rejects_virtual_materialized_collision(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "blocked.xml").write_text("materialized", encoding="utf-8")

    with pytest.raises(RealisticPackError, match="collides"):
        git_tree_sha(
            root,
            virtual_entries=(("blocked.xml", "100644", "1" * 40),),
        )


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


def _expected_overlay_tree(root: Path) -> str:
    # Independently pinned by `git mktree` for Configuration.xml plus the two virtual entries.
    return "243bdc13bf06257d198b7a4980a1963078e487eb"
