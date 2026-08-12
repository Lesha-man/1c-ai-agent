from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.cc_1c_skills.catalog import (
    PINNED_REVISION,
    REVISION_MARKER,
    SkillCatalog,
    SkillCatalogError,
    SkillCatalogErrorKind,
)


def _valid_root(tmp_path: Path) -> Path:
    root = tmp_path / "real"
    skill = root / ".claude/skills/cf-info"
    skill.mkdir(parents=True)
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    (skill / "SKILL.md").write_text(
        "---\nname: cf-info\ndescription: Inspect configuration\n---\nRead only.\n",
        encoding="utf-8",
    )
    return root


def test_catalog_rejects_symlink_materialization_root_when_supported(tmp_path: Path) -> None:
    root = _valid_root(tmp_path)
    linked = tmp_path / "linked"
    try:
        os.symlink(root, linked, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation is unavailable on this runner")

    with pytest.raises(SkillCatalogError) as captured:
        SkillCatalog(linked)
    assert captured.value.kind is SkillCatalogErrorKind.MATERIALIZATION_INVALID


def test_catalog_rejects_symlink_revision_marker_when_supported(tmp_path: Path) -> None:
    root = _valid_root(tmp_path)
    marker = root / REVISION_MARKER
    marker.unlink()
    outside = tmp_path / "revision.txt"
    outside.write_text(PINNED_REVISION + "\n", encoding="ascii")
    try:
        os.symlink(outside, marker)
    except (OSError, NotImplementedError):
        pytest.skip("file symlink creation is unavailable on this runner")

    with pytest.raises(SkillCatalogError) as captured:
        SkillCatalog(root)
    assert captured.value.kind is SkillCatalogErrorKind.MATERIALIZATION_INVALID


def test_load_context_reports_typed_budget_exhaustion(tmp_path: Path) -> None:
    root = _valid_root(tmp_path)
    second = root / ".claude/skills/form-info"
    second.mkdir(parents=True)
    (second / "SKILL.md").write_text(
        "---\nname: form-info\ndescription: Inspect form\n---\nRead only.\n",
        encoding="utf-8",
    )
    catalog = SkillCatalog(root)
    first_size = catalog.load("cf-info").context_bytes

    with pytest.raises(SkillCatalogError) as captured:
        catalog.load_context(
            ("cf-info", "form-info"),
            max_context_bytes=first_size,
        )
    assert captured.value.kind is SkillCatalogErrorKind.SIZE_LIMIT


def test_lazy_resource_read_rejects_identity_swap_before_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _valid_root(tmp_path)
    resource = root / ".claude/skills/cf-info/reference.md"
    resource.write_bytes(b"expected\n")
    replacement = tmp_path / "replacement.md"
    replacement.write_bytes(b"outside replacement\n")
    catalog = SkillCatalog(root)
    original_open = os.open
    swapped = False

    def racing_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped
        if not swapped and Path(path) == resource:
            resource.unlink()
            os.replace(replacement, resource)
            swapped = True
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", racing_open)

    with pytest.raises(SkillCatalogError) as captured:
        catalog.load("cf-info", resources=("reference.md",))
    assert swapped
    assert captured.value.kind is SkillCatalogErrorKind.UNSAFE_RESOURCE
    assert "changed identity" in str(captured.value)


def test_duplicate_platform_copy_rejects_different_resource_bytes(tmp_path: Path) -> None:
    root = _valid_root(tmp_path)
    claude = root / ".claude/skills/cf-info"
    (claude / "reference.md").write_bytes(b"claude semantics\n")
    codex = root / ".codex/skills/cf-info"
    codex.mkdir(parents=True)
    (codex / "SKILL.md").write_bytes((claude / "SKILL.md").read_bytes())
    (codex / "reference.md").write_bytes(b"different codex semantics\n")

    with pytest.raises(SkillCatalogError) as captured:
        SkillCatalog(root)
    assert captured.value.kind is SkillCatalogErrorKind.DUPLICATE_SKILL
