from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from scripts.run_realistic_luna_canary import (
    CANARY_ATTRIBUTE,
    CANARY_MAX_MODEL_TURNS,
    CANARY_MODEL,
    CANARY_REASONING_EFFORT,
    CANARY_STRING_LENGTH,
    CANARY_TASK_SECONDS,
    _goal,
    _select_catalog,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"
BRANCH = "chatgpt-code-agent-1/issue-34-realistic-benchmark"


def test_luna_canary_is_one_small_real_metadata_task(tmp_path: Path) -> None:
    skipped = tmp_path / "Catalogs" / "Already.xml"
    target = tmp_path / "Catalogs" / "Target.xml"
    skipped.parent.mkdir()
    skipped.write_text(f"<Name>{CANARY_ATTRIBUTE}</Name>", encoding="utf-8")
    target.write_text("<Catalog><Name>Target</Name></Catalog>", encoding="utf-8")
    source = SimpleNamespace(
        metadata=(
            SimpleNamespace(relative="Catalogs/Already.xml", path=skipped),
            SimpleNamespace(relative="Catalogs/Target.xml", path=target),
        )
    )

    name, path = _select_catalog(source)
    goal = _goal(name)

    assert CANARY_MODEL == "gpt-5.6-luna"
    assert CANARY_REASONING_EFFORT == "low"
    assert CANARY_MAX_MODEL_TURNS == 4
    assert CANARY_TASK_SECONDS == 240.0
    assert CANARY_STRING_LENGTH == 20
    assert (name, path) == ("Target", "Catalogs/Target.xml")
    assert "справочник `Target`" in goal
    assert f"`{CANARY_ATTRIBUTE}`" in goal
    assert "Строка(20)" in goal
    assert "Других изменений не вносите" in goal


def test_luna_canary_workflow_is_branch_auto_run_and_bounded() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "push:" in text
    assert BRANCH in text
    assert "cancel-in-progress: true" in text
    assert "workflow_dispatch:" in text
    assert "OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in text
    assert "ONEC_PAID_MODEL_BROKER_URL: ''" in text
    assert "gpt-5.6-luna" in text
    assert 'reasoning_effort = "low"' in text
    assert 'max_attempts = 1' in text
    assert 'max_cycles = 1' in text
    assert "run_realistic_luna_canary.py" in text
    assert "smoke-private-cf-source.ps1" in text
    assert "-PreservePreparedRun" in text
    assert "Run focused static and unit checks before model use" in text
