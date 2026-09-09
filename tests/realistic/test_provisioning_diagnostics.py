from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.realistic.private_tasks import RealisticTaskPackError
from tests.realistic.runner import _prepare_task_environment
from tools.onec import OperationScope, OperationStatus


@pytest.mark.asyncio
async def test_failed_seed_load_preserves_bounded_structured_diagnostics(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "1Cv8.1CD").write_bytes(b"baseline")

    class Environment:
        async def clone_from_baseline(self, source: Path, controls: Any) -> bool:
            del controls
            assert source == baseline.resolve()
            calls.append("clone")
            return True

    class Mcp:
        async def load_changes(self, paths: Any, scope: OperationScope, controls: Any) -> Any:
            del scope, controls
            assert tuple(path.value for path in paths) == (
                "Catalogs/Items.xml",
                "Catalogs/Items/Ext/ObjectModule.bsl",
            )
            calls.append("targeted-load")
            return SimpleNamespace(
                status=OperationStatus.UNKNOWN,
                failure=SimpleNamespace(
                    kind=SimpleNamespace(value="unknown_state"),
                    retryability=SimpleNamespace(value="after_reconciliation"),
                    mutation_state=SimpleNamespace(value="unknown"),
                    message="native load state is uncertain",
                ),
                diagnostics=(
                    SimpleNamespace(
                        code="mcp.protocol",
                        message="metadata object load was rejected",
                        raw_excerpt="raw-private-diagnostic-must-not-leak",
                    ),
                ),
            )

    session = cast(
        Any,
        SimpleNamespace(
            environment=Environment(),
            recovery=SimpleNamespace(mcp=Mcp()),
        ),
    )
    config = cast(
        Any,
        SimpleNamespace(runtime_controls=SimpleNamespace(operation=object())),
    )
    target = cast(
        Any,
        SimpleNamespace(object_type="Catalog", name="Items", reference="Catalog.Items"),
    )

    with pytest.raises(RealisticTaskPackError) as captured:
        await _prepare_task_environment(
            session,
            config,
            baseline.resolve(),
            "Catalogs/Items/Ext/ObjectModule.bsl",
            target,
        )

    message = str(captured.value)
    assert calls == ["clone", "targeted-load"]
    assert "status=unknown" in message
    assert "failure=unknown_state" in message
    assert "retryability=after_reconciliation" in message
    assert "mutation_state=unknown" in message
    assert "native load state is uncertain" in message
    assert "diagnostic=mcp.protocol: metadata object load was rejected" in message
    assert "raw-private-diagnostic-must-not-leak" not in message
