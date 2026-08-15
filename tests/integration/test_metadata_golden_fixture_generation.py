from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from integrations.cc_1c_skills.bootstrap import materialize as materialize_cc_1c_skills
from integrations.cc_1c_skills.catalog import PINNED_REVISION
from tests.integration import test_metadata_plan_onec_integration as metadata_integration
from tests.integration.test_executor_onec_integration import (
    FIXTURE,
    ROOT,
    _require_windows_onec,
    _run_setup_phase,
)
from tools.onec import ConfigurationTarget, SourcePath


@pytest.mark.integration
@pytest.mark.onec
def test_pinned_generator_emits_loadable_golden_metadata_fixture_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = _require_windows_onec()
    target = ConfigurationTarget("Catalog", "GoldenItem")
    source = SourcePath("Catalogs/GoldenItem.xml")
    monkeypatch.setattr(metadata_integration, "TARGET", target)
    monkeypatch.setattr(metadata_integration, "SOURCE", source)

    run_root = ROOT / ".tmp-integration" / f"golden-metadata-{uuid4().hex}"
    fixture_source = run_root / "fixture-source"
    skills_root = run_root / "cc-1c-skills"
    seed = run_root / "seed-infobase"
    infobase = run_root / "infobase"
    diagnostics = Path(os.environ.get("CI_RESULTS_DIR", str(run_root / "diagnostics")))
    candidate = diagnostics / "golden-fixture-candidate"

    run_root.mkdir(parents=True, exist_ok=False)
    shutil.copytree(FIXTURE, fixture_source)
    try:
        materialized = materialize_cc_1c_skills(skills_root)
        metadata_integration._compile_catalog(materialized, fixture_source, run_root)
        assert (fixture_source / source.value).is_file()

        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed};"],
            run_root,
            "create-golden-infobase",
        )
        seed.rename(infobase)
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(fixture_source),
                "-Format",
                "Hierarchical",
            ],
            run_root,
            "load-golden-fixture",
        )

        if candidate.exists():
            pytest.fail(f"golden fixture candidate path already exists: {candidate}")
        candidate.mkdir(parents=True)
        shutil.copy2(fixture_source / "Configuration.xml", candidate / "Configuration.xml")
        shutil.copytree(fixture_source / "Catalogs", candidate / "Catalogs")
        (candidate / "provenance.json").write_text(
            json.dumps(
                {
                    "repository": "Nikolay-Shirokov/cc-1c-skills",
                    "revision": PINNED_REVISION,
                    "generator": "meta-compile",
                    "target": target.reference,
                    "source": source.value,
                    "loaded_by_real_1c": True,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        if run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)
