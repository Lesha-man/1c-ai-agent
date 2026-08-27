from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.realistic.private_tasks import RealisticTaskPackError
from tests.realistic.runner import _prepare_task_environment
from tools.onec import OperationScope, OperationStatus


@pytest.mark.asyncio
async def test_seed_load_failure_reports_only_safe_structured_context(tmp_path: Path) -> None:
    calls: list[str] = []
    secret = r"PRIVATE-1C-DETAIL C:\owner\private\designer.out"
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "1Cv8.1CD").write_bytes(b"baseline")

    class Environment:
        settings = SimpleNamespace(onec_executable=tmp_path / "1cv8.exe")
        infobase_path = tmp_path / "task" / "infobase"

        async def clone_from_baseline(self, source: Path, controls: Any) -> bool:
            del controls
            assert source == baseline.resolve()
            calls.append("clone")
            return True

    class Mcp:
        async def load_changes(self, paths: Any, scope: OperationScope, controls: Any) -> Any:
            del paths, scope, controls
            calls.append("targeted-load")
            return SimpleNamespace(
                status=OperationStatus.UNKNOWN,
                failure=SimpleNamespace(
                    kind=SimpleNamespace(value="unknown_state"),
                    message=secret,
                ),
                diagnostics=(
                    SimpleNamespace(
                        code="mcp.protocol",
                        message=secret,
                        raw_excerpt=secret,
                    ),
                ),
            )

    session = cast(
        Any,
        SimpleNamespace(
            environment=Environment(),
            recovery=SimpleNamespace(mcp=Mcp()),
            paths=SimpleNamespace(evidence_root=tmp_path / "evidence"),
        ),
    )
    config = cast(
        Any,
        SimpleNamespace(runtime_controls=SimpleNamespace(operation=object())),
    )
    target = cast(Any, SimpleNamespace(reference="Catalog.Items"))

    with pytest.raises(RealisticTaskPackError) as captured:
        await _prepare_task_environment(
            session,
            config,
            baseline.resolve(),
            "Catalogs/Items/Ext/ObjectModule.bsl",
            target,
        )

    message = str(captured.value)
    assert "status=unknown" in message
    assert "failure=unknown_state" in message
    assert "diagnostics=mcp.protocol" in message
    assert secret not in message
    assert calls == ["clone", "targeted-load"]
