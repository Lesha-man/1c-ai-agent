from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from integrations.cc_1c_skills import PINNED_REVISION
from integrations.cc_1c_skills.bootstrap import SkillBootstrapError
from integrations.cc_1c_skills.bootstrap import materialize as materialize_skills
from integrations.onec_mcp import UPSTREAM_REVISION as MCP_REVISION
from integrations.onec_mcp.bootstrap import OneCMcpBootstrapError
from integrations.onec_mcp.bootstrap import materialize as materialize_mcp

from .models import BenchmarkError

_REPARSE_POINT = 0x400


@dataclass(frozen=True, slots=True)
class DependencyAttestation:
    skill_revision: str
    mcp_revision: str


def attest_dependency_materializations(
    *,
    skills_root: Path,
    mcp_root: Path,
) -> DependencyAttestation:
    """Attest the exact executable/procedural dependency bytes used by a live run."""

    skills = _require_real_directory(skills_root, "cc-1c-skills")
    mcp = _require_real_directory(mcp_root, "1C_mcp")
    try:
        # 1C_mcp's public materializer validates the marker, the complete audited
        # runtime allowlist, every pinned Git blob hash, and link/reparse safety.
        materialize_mcp(mcp)
    except OneCMcpBootstrapError as exc:
        raise BenchmarkError("configured 1C_mcp materialization does not match its pin") from exc

    # cc-1c-skills historically validates its marker/catalog but not every file byte.
    # Materialize a fresh copy of the immutable pinned tarball and compare the whole
    # selected tree, including the revision marker and LICENSE, before reporting the pin.
    parent = Path(tempfile.mkdtemp(prefix="onec-ai-benchmark-skills-attestation-"))
    fresh = parent / "cc-1c-skills"
    try:
        try:
            materialize_skills(fresh)
        except SkillBootstrapError as exc:
            raise BenchmarkError("cannot materialize pinned cc-1c-skills for attestation") from exc
        if _tree_manifest(skills) != _tree_manifest(fresh):
            raise BenchmarkError(
                "configured cc-1c-skills materialization does not match the pinned revision"
            )
    finally:
        shutil.rmtree(parent, ignore_errors=True)

    return DependencyAttestation(
        skill_revision=PINNED_REVISION,
        mcp_revision=MCP_REVISION,
    )


def _require_real_directory(path: Path, label: str) -> Path:
    candidate = Path(os.path.abspath(path))
    try:
        info = candidate.lstat()
    except OSError as exc:
        raise BenchmarkError(f"configured {label} materialization is unavailable") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise BenchmarkError(f"configured {label} materialization must be a real directory")
    return candidate


def _tree_manifest(root: Path) -> tuple[tuple[str, str], ...]:
    manifest: list[tuple[str, str]] = []
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
        except OSError as exc:
            raise BenchmarkError(f"cannot inspect dependency materialization: {directory}") from exc
        for path in entries:
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                raise BenchmarkError(f"cannot inspect dependency path: {relative}") from exc
            if stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
            ):
                raise BenchmarkError(
                    f"dependency materialization contains a link/reparse point: {relative}"
                )
            if stat.S_ISDIR(info.st_mode):
                stack.append(path)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise BenchmarkError(
                    f"dependency materialization contains a non-regular path: {relative}"
                )
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as exc:
                raise BenchmarkError(f"cannot read dependency path: {relative}") from exc
            manifest.append((relative, digest))
    return tuple(sorted(manifest))


__all__ = ["DependencyAttestation", "attest_dependency_materializations"]
