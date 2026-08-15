from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools, materialize_onec_mcp
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from integrations.runtime_tools import ProductOneCTools
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    EvidenceKind,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
TARGET = ConfigurationTarget("CommonModule", "М")
MODULE = SourcePath("CommonModules/М/Ext/Module.bsl")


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
async def test_local_runtime_semantic_composition_routes_real_fixture_and_cleans(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    diagnostics_root = Path(os.environ.get("CI_RESULTS_DIR", str(tmp_path / "diagnostics")))
    evidence = diagnostics_root / "local-runtime"
    source_root = tmp_path / "runtime-workspace"
    workspace_state = tmp_path / "runtime-workspace-state"
    run_root = tmp_path / "owned-runtime-test"
    mcp_root = tmp_path / "vendor" / "1C_mcp"
    shutil.copytree(FIXTURE, source_root)
    workspace = ResumableFilesystemWorkspace(source_root, state_root=workspace_state)
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(executable, workspace.root, run_root, evidence / "bootstrap")
    )
    controls = OperationControls(timeout_seconds=180)
    mcp: OneCMcpTools | None = None

    try:
        await environment.ensure(controls)
        assert (environment.infobase_path / "1Cv8.1CD").is_file()
        materialize_onec_mcp(mcp_root)
        mcp = OneCMcpTools(
            OneCMcpSettings(
                upstream_root=mcp_root,
                python_executable=Path(sys.executable).resolve(),
                source_root=workspace.root,
                workspace_root=workspace.root,
                evidence_root=evidence / "mcp",
                onec_executable=executable,
                disposable_test_infobase=environment.infobase_path,
            )
        )
        probed = await mcp.probe_capabilities(controls)
        probed.require(CapabilityName.READ_TEXT)
        probed.require(CapabilityName.DUMP_OBJECTS)
        probed.require(CapabilityName.LOAD_CHANGES)
        cli = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=environment.infobase_path,
                evidence_root=evidence / "cli",
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        tools = ProductOneCTools(mcp=mcp, cli=cli, workspace=workspace)
        manifest = tools.capabilities()
        for capability in (
            CapabilityName.SEARCH_CODE,
            CapabilityName.READ_TEXT,
            CapabilityName.WRITE_TEXT,
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.UPDATE_DATABASE,
        ):
            assert manifest.require(capability).available

        scope = OperationScope.partial((ResourceRef.from_target(TARGET),))
        dumped = await tools.dump_objects((TARGET,), scope, controls)
        assert dumped.status is OperationStatus.SUCCEEDED
        assert MODULE in (dumped.value or ())

        source = await tools.read_text(MODULE, controls)
        assert source.status is OperationStatus.SUCCEEDED
        assert source.value is not None and source.value.content.strip()

        checked = await tools.check_configuration(controls)
        assert checked.status is OperationStatus.SUCCEEDED
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in checked.evidence)
    finally:
        if mcp is not None:
            await mcp.close()
        workspace.cleanup()
        if run_root.exists():
            environment.cleanup()

    assert not run_root.exists()
    assert not workspace_state.exists()
