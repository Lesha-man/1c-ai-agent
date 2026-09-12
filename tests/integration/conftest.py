from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import resolve_onec_executable
from tests.integration.onec_baseline import OneCTestBaseline
from tools.onec import OperationControls

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


@pytest.fixture(scope="session")
def onec_testconfiguration_baseline(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[OneCTestBaseline]:
    """Build TestConfiguration once; consumers get byte-attested fresh clones."""

    if os.name != "nt":
        pytest.skip("shared real-1C baseline requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")

    root = tmp_path_factory.mktemp("onec-testconfiguration-baseline")
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    evidence_root = (
        Path(configured_diagnostics) / "shared-testconfiguration-baseline"
        if configured_diagnostics
        else root / "evidence"
    )
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            FIXTURE,
            root / "run",
            evidence_root,
        )
    )
    try:
        created = asyncio.run(
            environment.ensure(OperationControls(timeout_seconds=180.0))
        )
        if not created:
            raise AssertionError("shared real-1C baseline was not created fresh")
        baseline = OneCTestBaseline.capture(executable, environment.infobase_path)
        yield baseline
        baseline.assert_pristine()
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()
