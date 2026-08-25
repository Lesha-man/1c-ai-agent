from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "scripts" / "run-realistic-benchmark.py"
TASKS = ROOT / "tests" / "realistic" / "private_tasks.py"
RUNTIME = ROOT / "tests" / "realistic" / "runner.py"
INIT = ROOT / "tests" / "realistic" / "__init__.py"


def test_candidate_runner_uses_only_trusted_private_source_identity() -> None:
    text = ENTRYPOINT.read_text(encoding="utf-8")
    assert "ONEC_REALISTIC_SOURCE_PROFILE" in text
    assert "ONEC_REALISTIC_CF_SHA256" in text
    assert "owner-real-cf" in text
    assert 'source_origin=f"private-profile:{profile}"' in text
    assert "configuration_check_profile=ConfigurationCheckProfile.SERVER" in text
    assert "1C-Gitter" not in text
    assert "Stepa86" not in text
    assert "C:\\1c-ai-sources" not in text
    assert "load_manifest" not in text
    assert "source_fetch" not in text


def test_runtime_derived_tasks_do_not_embed_owner_configuration_names() -> None:
    text = TASKS.read_text(encoding="utf-8")
    assert "1C-Gitter" not in text
    assert "Stepa86" not in text
    assert "C:\\1c-ai-sources" not in text
    assert "derive_tasks" in text
    assert "Configuration.xml" in text


def test_candidate_has_no_removed_public_source_compatibility_shim() -> None:
    runtime = RUNTIME.read_text(encoding="utf-8")
    package = INIT.read_text(encoding="utf-8")
    assert "from .pack" not in runtime
    assert "from .provenance" not in runtime
    assert "load_manifest" not in runtime
    assert "sys.modules" not in package
    assert "from .private_tasks" in runtime
