from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from tools.onec import EvidenceKind, OperationControls, OperationStatus

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("local runtime 1C integration requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_local_runtime_disposable_environment_bootstraps_fixture_and_cleans(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    diagnostics_root = Path(os.environ.get("CI_RESULTS_DIR", str(tmp_path / "diagnostics")))
    evidence = diagnostics_root / "local-runtime"
    run_root = tmp_path / "owned-runtime-test"
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(executable, FIXTURE, run_root, evidence / "bootstrap")
    )
    controls = OperationControls(timeout_seconds=180)

    try:
        await environment.ensure(controls)
        assert (environment.infobase_path / "1Cv8.1CD").is_file()
        cli = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=environment.infobase_path,
                evidence_root=evidence / "cli-check",
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        result = await cli.check_configuration(controls)
        assert result.status is OperationStatus.SUCCEEDED
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in result.evidence)
    finally:
        if run_root.exists():
            environment.cleanup()

    assert not run_root.exists()
