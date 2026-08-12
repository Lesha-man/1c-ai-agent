from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

import pytest

import integrations.cc_1c_skills.bootstrap as bootstrap_module
from integrations.cc_1c_skills.bootstrap import SkillBootstrapError, materialize
from integrations.cc_1c_skills.catalog import (
    PINNED_REVISION,
    REVISION_MARKER,
    SkillCatalog,
    SkillCatalogError,
    SkillCatalogErrorKind,
)


def _skill_text() -> str:
    return "---\nname: cf-info\ndescription: Inspect configuration\n---\nRead only.\n"


def _valid_root(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "cc-1c-skills"
    skill = root / ".claude/skills/cf-info"
    skill.mkdir(parents=True)
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    (skill / "SKILL.md").write_text(_skill_text(), encoding="utf-8")
    return root, skill


def _archive(members: tuple[tuple[str, bytes], ...]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_load_rejects_instruction_bytes_changed_after_discovery(tmp_path: Path) -> None:
    root, skill = _valid_root(tmp_path)
    catalog = SkillCatalog(root)
    (skill / "SKILL.md").write_text(
        "---\nname: cf-info\ndescription: Inspect configuration\n---\nChanged later.\n",
        encoding="utf-8",
    )

    with pytest.raises(SkillCatalogError) as captured:
        catalog.load("cf-info")

    assert captured.value.kind is SkillCatalogErrorKind.MALFORMED_SKILL
    assert "changed since catalog discovery" in str(captured.value)


def test_load_rejects_duplicate_resource_aliases_after_normalization(tmp_path: Path) -> None:
    root, skill = _valid_root(tmp_path)
    (skill / "reference.md").write_text("details\n", encoding="utf-8")
    catalog = SkillCatalog(root)

    with pytest.raises(ValueError, match="duplicate normalized paths"):
        catalog.load("cf-info", resources=("reference.md", "./reference.md"))


def test_lazy_resource_read_rejects_replaced_ancestor_directory_when_supported(
    tmp_path: Path,
) -> None:
    root, skill = _valid_root(tmp_path)
    references = skill / "references"
    references.mkdir()
    (references / "reference.md").write_text("expected\n", encoding="utf-8")
    catalog = SkillCatalog(root)

    moved = tmp_path / "moved-references"
    references.rename(moved)
    outside = tmp_path / "outside-references"
    outside.mkdir()
    (outside / "reference.md").write_text("secret outside bytes\n", encoding="utf-8")
    try:
        os.symlink(outside, references, target_is_directory=True)
    except (OSError, NotImplementedError):
        moved.rename(references)
        pytest.skip("directory symlink creation is unavailable on this runner")

    with pytest.raises(SkillCatalogError) as captured:
        catalog.load("cf-info", resources=("references/reference.md",))

    assert captured.value.kind is SkillCatalogErrorKind.UNSAFE_RESOURCE
    assert "directory identity changed" in str(captured.value) or "real and non-link" in str(
        captured.value
    )


def test_materialize_rejects_corrupt_existing_pinned_cache_without_downloading(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "materialized"
    destination.mkdir()
    (destination / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")

    with pytest.raises(SkillBootstrapError, match="existing pinned materialization is invalid"):
        materialize(
            destination,
            http_get=lambda *_args: pytest.fail("corrupt pinned cache must not trigger download"),
        )


def test_materialize_reports_cleanup_failure_without_losing_primary_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_message = "pinned cc-1c-skills archive is not a valid gzip tar"

    def cleanup_failure(_path: Path) -> None:
        raise PermissionError("scanner keeps partial cache open")

    monkeypatch.setattr(vars(bootstrap_module)["shutil"], "rmtree", cleanup_failure)

    with pytest.raises(SkillBootstrapError) as captured:
        materialize(tmp_path / "materialized", http_get=lambda *_args: b"not a gzip tar")

    assert "additionally failed to remove partial materialization" in str(captured.value)
    assert "scanner keeps partial cache open" in str(captured.value)
    assert isinstance(captured.value.__cause__, SkillBootstrapError)
    assert primary_message in str(captured.value.__cause__)


def test_materialize_rejects_case_aliases_before_platform_specific_writes(tmp_path: Path) -> None:
    archive = _archive(
        (
            (
                "cc-1c-skills-pin/.claude/skills/cf-info/SKILL.md",
                _skill_text().encode("utf-8"),
            ),
            (
                "cc-1c-skills-pin/.claude/skills/CF-INFO/skill.md",
                _skill_text().encode("utf-8"),
            ),
        )
    )

    with pytest.raises(SkillBootstrapError, match="alias the same portable target"):
        materialize(tmp_path / "materialized", http_get=lambda *_args: archive)


@pytest.mark.parametrize("leaf", ["notes:stream", "NUL.txt", "trailing.", "trailing "])
def test_materialize_rejects_windows_nonportable_archive_components(
    tmp_path: Path,
    leaf: str,
) -> None:
    archive = _archive(((f"cc-1c-skills-pin/.claude/skills/cf-info/{leaf}", b"unsafe\n"),))

    with pytest.raises(SkillBootstrapError, match="unsafe portable archive path"):
        materialize(tmp_path / "materialized", http_get=lambda *_args: archive)


def test_materialize_accepts_standard_top_level_directory_entry(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    data = _skill_text().encode("utf-8")
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        root = tarfile.TarInfo("cc-1c-skills-pin/")
        root.type = tarfile.DIRTYPE
        bundle.addfile(root)
        skill = tarfile.TarInfo("cc-1c-skills-pin/.claude/skills/cf-info/SKILL.md")
        skill.size = len(data)
        bundle.addfile(skill, io.BytesIO(data))

    destination = materialize(
        tmp_path / "materialized",
        http_get=lambda *_args: buffer.getvalue(),
    )

    assert (destination / ".claude/skills/cf-info/SKILL.md").read_bytes() == data
    assert (destination / REVISION_MARKER).read_text(encoding="ascii").strip() == PINNED_REVISION


def test_materialize_still_rejects_single_component_files(tmp_path: Path) -> None:
    archive = _archive((("cc-1c-skills-pin", b"not a directory entry\n"),))

    with pytest.raises(SkillBootstrapError, match="unsafe archive path"):
        materialize(tmp_path / "materialized", http_get=lambda *_args: archive)
