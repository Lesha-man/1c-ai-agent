from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "run-realistic-benchmark.py"
TASKS = ROOT / "tests" / "realistic" / "private_tasks.py"


def test_candidate_runner_uses_only_trusted_private_source_identity() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    assert "ONEC_REALISTIC_SOURCE_PROFILE" in text
    assert "ONEC_REALISTIC_CF_SHA256" in text
    assert "owner-real-cf" in text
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
