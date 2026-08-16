from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from integrations.cc_1c_skills import SkillCatalog

from ._cc1c_paths import (
    absolute,
    port_available,
    require_child,
    require_real_directory,
    require_real_file,
    runtime_matches_pinned_source,
)

_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


@dataclass(frozen=True, slots=True)
class Cc1cWebTestSettings:
    run_id: str
    run_root: Path
    infobase_path: Path
    evidence_root: Path
    cc_skills_root: Path
    runtime_root: Path
    onec_bin: Path
    apache_root: Path
    publication_name: str
    port: int
    run_marker_value: str | None = None

    def __post_init__(self) -> None:
        run_id = self.run_id.strip()
        if not _SAFE_NAME.fullmatch(run_id):
            raise ValueError("run_id must be a safe lowercase run-owned identifier")
        publication = self.publication_name.strip().lower()
        if not _SAFE_NAME.fullmatch(publication):
            raise ValueError("publication_name must be a safe lowercase identifier")
        marker_value = run_id if self.run_marker_value is None else self.run_marker_value.strip()
        if not marker_value or "\x00" in marker_value or len(marker_value) > 128:
            raise ValueError("run_marker_value must be a bounded non-empty marker")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1024 <= self.port <= 65535
        ):
            raise ValueError("publication port must be between 1024 and 65535")
        run_root = absolute(self.run_root)
        infobase = absolute(self.infobase_path)
        evidence = absolute(self.evidence_root)
        cc_root = absolute(self.cc_skills_root)
        runtime = absolute(self.runtime_root)
        onec_bin = absolute(self.onec_bin)
        apache = absolute(self.apache_root)
        require_real_directory(run_root, "run_root")
        require_child(infobase, run_root, "infobase_path")
        require_child(apache, run_root, "apache_root")
        require_child(runtime, run_root, "runtime_root")
        require_child(cc_root, run_root, "cc_skills_root")
        if apache.exists() or apache.is_symlink():
            raise ValueError(
                "apache_root must not already exist; backend owns its run-specific copy"
            )
        if evidence == run_root or run_root in evidence.parents:
            raise ValueError("evidence_root must be outside disposable run_root")
        require_real_directory(evidence, "evidence_root")
        marker = run_root / ".onec-ai-disposable-test"
        require_real_file(marker, "disposable run marker")
        if marker.read_text(encoding="utf-8").strip() != marker_value:
            raise ValueError("run_root is not marked as this adapter's disposable TEST run")
        require_real_directory(infobase, "infobase_path")
        require_real_file(infobase / "1Cv8.1CD", "disposable infobase database")
        require_real_directory(runtime, "runtime_root")
        require_real_directory(cc_root, "cc_skills_root")
        require_real_file(onec_bin / "1cv8.exe", "1C platform executable")
        SkillCatalog(cc_root)
        if not runtime_matches_pinned_source(cc_root, runtime):
            raise ValueError("Enterprise runtime source does not match pinned cc-1c-skills")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "publication_name", publication)
        object.__setattr__(self, "run_marker_value", marker_value)
        object.__setattr__(self, "run_root", run_root)
        object.__setattr__(self, "infobase_path", infobase)
        object.__setattr__(self, "evidence_root", evidence)
        object.__setattr__(self, "cc_skills_root", cc_root)
        object.__setattr__(self, "runtime_root", runtime)
        object.__setattr__(self, "onec_bin", onec_bin)
        object.__setattr__(self, "apache_root", apache)


def _port_available(port: int) -> bool:
    return port_available(port)
