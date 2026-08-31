from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.run_realistic_luna_canary import (
    CANARY_ATTRIBUTE,
    CANARY_MAX_MODEL_TURNS,
    CANARY_MODEL,
    CANARY_REASONING_EFFORT,
    CANARY_STRING_LENGTH,
    CANARY_TASK_SECONDS,
    _attest_product_commit,
    _goal,
    _materialize_dispatch_workspace,
    _ModelDispatchReached,
    _select_catalog,
    _wrap_async_method,
)
from tests.realistic.private_tasks import prepare_source

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"
SMOKE_WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"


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
    assert CANARY_MAX_MODEL_TURNS == 1
    assert CANARY_TASK_SECONDS == 240.0
    assert CANARY_STRING_LENGTH == 20
    assert (name, path) == ("Target", "Catalogs/Target.xml")
    assert "справочник `Target`" in goal
    assert f"`{CANARY_ATTRIBUTE}`" in goal
    assert "Строка(20)" in goal
    assert "Других изменений не вносите" in goal


def test_luna_canary_indexes_a_real_hierarchical_catalog_shape(tmp_path: Path) -> None:
    (tmp_path / "Configuration.xml").write_text("<Configuration />", encoding="utf-8")
    catalog = tmp_path / "Catalogs" / "Target.xml"
    catalog.parent.mkdir()
    catalog.write_text("<Catalog><Name>Target</Name></Catalog>", encoding="utf-8")

    source = prepare_source(tmp_path)

    assert _select_catalog(source) == ("Target", "Catalogs/Target.xml")


def test_luna_canary_materializes_only_real_dispatch_source_slice(tmp_path: Path) -> None:
    (tmp_path / "Configuration.xml").write_bytes(b"<Configuration />")
    target = tmp_path / "Catalogs" / "Target.xml"
    target.parent.mkdir()
    target.write_bytes(b"<Catalog><Name>Target</Name></Catalog>")
    unrelated = tmp_path / "CommonModules" / "Huge" / "Ext" / "Module.bsl"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"Procedure Huge()\nEndProcedure\n")

    source = prepare_source(tmp_path)
    destination = tmp_path / "dispatch-source"

    selected = _materialize_dispatch_workspace(source, "Catalogs/Target.xml", destination)

    assert selected == ("Configuration.xml", "Catalogs/Target.xml")
    assert (destination / "Configuration.xml").read_bytes() == b"<Configuration />"
    assert (destination / "Catalogs" / "Target.xml").read_bytes() == (
        b"<Catalog><Name>Target</Name></Catalog>"
    )
    assert not (destination / "CommonModules").exists()


def test_luna_canary_attests_detached_head_without_git_executable(tmp_path: Path) -> None:
    commit = "a" * 40
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text(commit + "\n", encoding="ascii")

    assert _attest_product_commit(commit, repository_root=tmp_path) == commit


@pytest.mark.asyncio
async def test_luna_canary_stops_only_after_real_model_invoke_returns() -> None:
    class Model:
        calls: int = 0

        async def invoke(self) -> object:
            self.calls += 1
            return object()

    model = Model()
    _wrap_async_method(model, "invoke", "planner-model-invoke", stop_after=True)

    with pytest.raises(_ModelDispatchReached):
        await model.invoke()

    assert model.calls == 1


def test_luna_canary_runs_before_pr68_smoke_and_is_bounded() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    smoke = SMOKE_WORKFLOW.read_text(encoding="utf-8")

    assert "workflow_call:" in text
    assert "product_sha:" in text
    assert "ref: ${{ inputs.product_sha }}" in text
    assert "OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in text
    assert "ONEC_PAID_MODEL_BROKER_URL: ''" in text
    assert "gpt-5.6-luna" in text
    assert 'reasoning_effort = "low"' in text
    assert "max_attempts = 1" in text
    assert "max_cycles = 1" in text
    assert "run_realistic_luna_canary.py" in text
    assert "smoke-private-cf-source.ps1" in text
    assert "-PreservePreparedRun" in text
    assert "Run focused static and unit checks before model use" in text
    assert ".git\\HEAD" in text
    assert "git rev-parse HEAD" not in text

    assert "github.event.pull_request.number == 68" in smoke
    assert "uses: ./.github/workflows/realistic-luna-canary.yml" in smoke
    assert "product_sha: ${{ github.event.pull_request.head.sha }}" in smoke
    assert "needs: realistic-luna-canary" in smoke
    assert "needs.realistic-luna-canary.result == 'success'" in smoke
