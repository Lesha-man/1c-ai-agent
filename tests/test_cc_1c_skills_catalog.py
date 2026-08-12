from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from integrations.cc_1c_skills.bootstrap import (
    SkillBootstrapError,
    check_for_update,
    materialize,
)
from integrations.cc_1c_skills.catalog import (
    PINNED_REVISION,
    REVISION_MARKER,
    UPSTREAM_REPOSITORY,
    SkillCatalog,
    SkillCatalogError,
    SkillCatalogErrorKind,
)


def _skill_text(name: str, description: str, body: str = "Use the semantic workflow.\n") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "allowed-tools: Bash, Read\n"
        "---\n"
        f"{body}"
    )


def _materialized_root(tmp_path: Path) -> Path:
    root = tmp_path / "cc-1c-skills"
    root.mkdir()
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    return root


def _add_skill(
    root: Path,
    platform_root: str,
    name: str,
    *,
    description: str = "Inspect 1C configuration metadata",
    resources: dict[str, str] | None = None,
) -> Path:
    skill_dir = root / platform_root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(_skill_text(name, description), encoding="utf-8")
    for relative, text in (resources or {}).items():
        path = skill_dir / Path(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return skill_dir


def _archive(members: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
        if symlink is not None:
            info = tarfile.TarInfo(symlink)
            info.type = tarfile.SYMTYPE
            info.linkname = "../../outside"
            bundle.addfile(info)
    return buffer.getvalue()


def test_catalog_lists_searches_and_lazy_loads_with_exact_provenance(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    _add_skill(
        root,
        ".claude/skills",
        "cf-info",
        resources={"scripts/inspect.py": "print('data only')\n", "reference.md": "details\n"},
    )

    catalog = SkillCatalog(root)
    descriptors = catalog.list()
    assert len(descriptors) == 1
    descriptor = descriptors[0]
    assert descriptor.skill_id == "cf-info"
    assert "configuration" in descriptor.tags
    assert descriptor.prerequisites == ("python",)
    assert descriptor.provenance.repository == UPSTREAM_REPOSITORY
    assert descriptor.provenance.revision == PINNED_REVISION
    assert descriptor.provenance.source_path == ".claude/skills/cf-info/SKILL.md"

    assert catalog.search("metadata") == (descriptor,)
    assert catalog.search("", tags=("configuration",)) == (descriptor,)

    loaded = catalog.load("cf-info", resources=("reference.md",))
    assert "allowed-tools: Bash, Read" in loaded.instruction
    assert [resource.path for resource in loaded.resources] == ["reference.md"]
    assert loaded.resources[0].sha256 == hashlib.sha256(b"details\n").hexdigest()
    assert "scripts/inspect.py" not in {resource.path for resource in loaded.resources}


def test_catalog_normalizes_codex_style_root_without_provider_specific_api(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    _add_skill(root, ".codex/skills", "form-info", description="Inspect a managed form")

    catalog = SkillCatalog(root)
    descriptor = catalog.get("form-info")
    assert descriptor.source_path == ".codex/skills/form-info/SKILL.md"
    assert "form" in descriptor.tags


def test_catalog_rejects_wrong_revision_and_malformed_skill(tmp_path: Path) -> None:
    wrong = tmp_path / "wrong"
    wrong.mkdir()
    (wrong / REVISION_MARKER).write_text("0" * 40 + "\n", encoding="ascii")
    _add_skill(wrong, ".claude/skills", "cf-info")
    with pytest.raises(SkillCatalogError) as captured:
        SkillCatalog(wrong)
    assert captured.value.kind is SkillCatalogErrorKind.MATERIALIZATION_INVALID

    root = _materialized_root(tmp_path)
    skill = root / ".claude/skills/bad"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("no frontmatter\n", encoding="utf-8")
    with pytest.raises(SkillCatalogError) as malformed:
        SkillCatalog(root)
    assert malformed.value.kind is SkillCatalogErrorKind.MALFORMED_SKILL


def test_catalog_rejects_conflicting_platform_copies(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    _add_skill(root, ".claude/skills", "cf-info", description="first description")
    _add_skill(root, ".codex/skills", "cf-info", description="different description")

    with pytest.raises(SkillCatalogError) as captured:
        SkillCatalog(root)
    assert captured.value.kind is SkillCatalogErrorKind.DUPLICATE_SKILL


def test_catalog_bounds_context_and_rejects_resource_escape(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    _add_skill(root, ".claude/skills", "cf-info", resources={"reference.md": "x" * 100})
    catalog = SkillCatalog(root)

    with pytest.raises(SkillCatalogError) as bounded:
        catalog.load("cf-info", resources=("reference.md",), max_context_bytes=80)
    assert bounded.value.kind is SkillCatalogErrorKind.SIZE_LIMIT

    with pytest.raises(SkillCatalogError) as escaped:
        catalog.load("cf-info", resources=("../outside.txt",))
    assert escaped.value.kind is SkillCatalogErrorKind.UNSAFE_RESOURCE


def test_upstream_scripts_are_catalog_data_not_execution_authorization(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    _add_skill(
        root,
        ".claude/skills",
        "db-info",
        resources={"scripts/mutate.ps1": "throw 'must not be executed by catalog'\n"},
    )
    catalog = SkillCatalog(root)
    loaded = catalog.load("db-info", resources=("scripts/mutate.ps1",))

    assert loaded.resources[0].text.startswith("throw")
    assert not any(name.startswith("run") or name.startswith("exec") for name in dir(catalog))


def test_materialize_extracts_only_pinned_skills_and_license(tmp_path: Path) -> None:
    archive = _archive(
        {
            "cc-1c-skills-pin/.claude/skills/cf-info/SKILL.md": _skill_text(
                "cf-info", "Inspect configuration"
            ).encode(),
            "cc-1c-skills-pin/.claude/skills/cf-info/scripts/info.py": b"print('info')\n",
            "cc-1c-skills-pin/LICENSE": b"MIT license\n",
            "cc-1c-skills-pin/README.md": b"not materialized\n",
        }
    )

    destination = tmp_path / "materialized"
    materialize(destination, http_get=lambda _url, _limit: archive)

    assert (destination / REVISION_MARKER).read_text(encoding="ascii").strip() == PINNED_REVISION
    assert (destination / ".claude/skills/cf-info/SKILL.md").is_file()
    assert (destination / "LICENSE").read_bytes() == b"MIT license\n"
    assert not (destination / "README.md").exists()
    assert SkillCatalog(destination).get("cf-info").skill_id == "cf-info"
    assert materialize(destination, http_get=lambda *_args: pytest.fail("must be idempotent")) == destination


def test_materialize_refuses_unsafe_archive_and_existing_other_revision(tmp_path: Path) -> None:
    unsafe = _archive(
        {"cc-1c-skills-pin/.claude/skills/cf-info/SKILL.md": b"safe\n"},
        symlink="cc-1c-skills-pin/.claude/skills/cf-info/link",
    )
    with pytest.raises(SkillBootstrapError):
        materialize(tmp_path / "unsafe", http_get=lambda _url, _limit: unsafe)

    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / REVISION_MARKER).write_text("1" * 40 + "\n", encoding="ascii")
    with pytest.raises(SkillBootstrapError):
        materialize(existing, http_get=lambda *_args: pytest.fail("must not download"))


def test_update_check_reports_new_revision_without_mutating_materialization(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    _add_skill(root, ".claude/skills", "cf-info")
    newer = "a" * 40

    result = check_for_update(
        http_get=lambda _url, _limit: json.dumps({"sha": newer}).encode("utf-8")
    )

    assert result.pinned_revision == PINNED_REVISION
    assert result.upstream_revision == newer
    assert result.update_available
    assert (root / REVISION_MARKER).read_text(encoding="ascii").strip() == PINNED_REVISION


def test_materialize_rejects_archive_traversal(tmp_path: Path) -> None:
    archive = _archive({"cc-1c-skills-pin/../outside.txt": b"escape"})
    with pytest.raises(SkillBootstrapError):
        materialize(tmp_path / "unsafe", http_get=lambda _url, _limit: archive)
    assert not (tmp_path / "outside.txt").exists()


def test_catalog_rejects_symlink_resource_when_supported(tmp_path: Path) -> None:
    root = _materialized_root(tmp_path)
    skill_dir = _add_skill(root, ".claude/skills", "cf-info")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        os.symlink(outside, skill_dir / "linked.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable on this runner")

    with pytest.raises(SkillCatalogError) as captured:
        SkillCatalog(root)
    assert captured.value.kind is SkillCatalogErrorKind.UNSAFE_RESOURCE
