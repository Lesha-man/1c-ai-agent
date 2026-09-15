from __future__ import annotations

from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tests.realistic.private_tasks import materialize_seeded_task
from tests.test_disposable_onec import _Updater
from tools.onec import OperationControls


def test_seeded_source_materialization_copies_real_tree_and_mutates_only_target(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    target = source / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    target.parent.mkdir(parents=True)
    (source / "Configuration.xml").write_text("<Configuration />\n", encoding="utf-8")
    target.write_text("Procedure Test()\n    Value = 1;\nEndProcedure\n", encoding="utf-8")
    unrelated = source / "Catalogs" / "Other.xml"
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    unrelated.write_text("<Other>unchanged</Other>\n", encoding="utf-8")

    destination = tmp_path / "task-workspace"
    snapshot = materialize_seeded_task(
        source,
        {
            "target_path": "Catalogs/Items/Ext/ObjectModule.bsl",
            "mutation": {"before": "Value = 1;", "after": "Value = 2;"},
        },
        destination,
        timeout_seconds=5.0,
    )

    assert "Value = 2;" in (destination / target.relative_to(source)).read_text(encoding="utf-8")
    assert "Value = 1;" in target.read_text(encoding="utf-8")
    assert (destination / unrelated.relative_to(source)).read_bytes() == unrelated.read_bytes()
    assert snapshot.startswith("sha256:")


class _SuccessfulOneCRunner:
    def __init__(self) -> None:
        self.requests: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        result_index = request.arguments.index("/DumpResult") + 1
        result_path = Path(request.arguments[result_index])
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text("0", encoding="utf-8")
        return ProcessOutcome(True, 0, 0.01)


@pytest.mark.asyncio
async def test_baseline_clone_materializes_ready_test_through_environment_api(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    source = tmp_path / "source"
    source.mkdir()
    (source / "Configuration.xml").write_text("<Configuration />\n", encoding="utf-8")
    baseline = tmp_path / "trusted-baseline"
    baseline.mkdir()
    (baseline / "1Cv8.1CD").write_bytes(b"trusted database bytes")
    task_parent = tmp_path / "task"
    task_parent.mkdir()
    runner = _SuccessfulOneCRunner()
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            source,
            task_parent / "onec-run",
            tmp_path / "evidence",
        ),
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )
    controls = OperationControls(timeout_seconds=5.0)

    created = await environment.clone_from_baseline(baseline, controls)

    assert created
    assert (environment.infobase_path / "1Cv8.1CD").read_bytes() == b"trusted database bytes"
    assert len(runner.requests) == 1
    assert "/ManageCfgSupport" in runner.requests[0].arguments
    assert await environment.ensure(controls) is False
    assert len(runner.requests) == 1
    environment.cleanup()
