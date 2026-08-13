from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from integrations.onec_cli import resolve_onec_executable
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.bootstrap import materialize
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
_TARGET = ConfigurationTarget("CommonModule", "М")
_MODULE = SourcePath("CommonModules/М/Ext/Module.bsl")
_MARKER = "// onec_mcp mapped load verification marker"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("1C_mcp integration requires the configured Windows 1C runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _read_native_result(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").strip()
    return data.decode("utf-8-sig").strip()


def _run_setup_phase(
    executable: Path,
    arguments: list[str],
    diagnostics: Path,
    phase: str,
) -> None:
    log_path = diagnostics / f"{phase}.log"
    result_path = diagnostics / f"{phase}.result"
    completed = subprocess.run(
        [
            str(executable),
            *arguments,
            "/Out",
            str(log_path),
            "/DumpResult",
            str(result_path),
            "/DisableStartupDialogs",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    native = _read_native_result(result_path) if result_path.is_file() else "<missing>"
    if completed.returncode != 0 or native != "0":
        tail = ""
        if log_path.is_file():
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
        pytest.fail(
            f"{phase} failed: process={completed.returncode}; native={native}\n"
            f"stdout:\n{completed.stdout[-4000:]}\n"
            f"stderr:\n{completed.stderr[-4000:]}\n"
            f"/Out tail:\n{tail}"
        )


def _settings(
    *,
    upstream: Path,
    executable: Path,
    infobase: Path,
    workspace: Path,
    evidence: Path,
) -> OneCMcpSettings:
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=workspace,
        workspace_root=workspace,
        evidence_root=evidence,
        onec_executable=executable,
        disposable_test_infobase=infobase,
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_mapped_mcp_dump_load_round_trip_on_fresh_fixture(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    run_root = tmp_path / "onec-mcp-round-trip"
    seed_infobase = run_root / "seed"
    infobase = run_root / "База MCP с пробелом"
    workspace = run_root / "dump"
    verify_workspace = run_root / "verify-dump"
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "onec-mcp-integration-results"
    )
    diagnostics = diagnostics_parent / f"mapped-round-trip-{uuid4().hex}"
    upstream = run_root / "vendor" / "1C_mcp"
    run_root.mkdir()
    workspace.mkdir()
    verify_workspace.mkdir()
    diagnostics.mkdir(parents=True)

    first: OneCMcpTools | None = None
    verifier: OneCMcpTools | None = None
    try:
        materialize(upstream)
        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed_infobase};"],
            diagnostics,
            "00-create-infobase",
        )
        assert (seed_infobase / "1Cv8.1CD").is_file()
        seed_infobase.rename(infobase)
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(FIXTURE),
                "-Format",
                "Hierarchical",
            ],
            diagnostics,
            "10-load-fixture",
        )

        scope = OperationScope.partial((ResourceRef.from_target(_TARGET),))
        controls = OperationControls(timeout_seconds=150)
        first = OneCMcpTools(
            _settings(
                upstream=upstream,
                executable=executable,
                infobase=infobase,
                workspace=workspace,
                evidence=diagnostics / "adapter",
            )
        )
        manifest = await first.probe_capabilities(controls)
        assert manifest.require(CapabilityName.DUMP_OBJECTS).available
        assert manifest.require(CapabilityName.LOAD_CHANGES).available

        dumped = await first.dump_objects((_TARGET,), scope, controls)
        assert dumped.status is OperationStatus.SUCCEEDED
        assert dumped.value is not None
        assert _MODULE in dumped.value
        module_path = workspace / _MODULE.value
        original = module_path.read_text(encoding="utf-8")
        module_path.write_text(original.rstrip() + "\n" + _MARKER + "\n", encoding="utf-8")

        loaded = await first.load_changes((_MODULE,), scope, controls)
        assert loaded.status is OperationStatus.SUCCEEDED
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in loaded.evidence)
        for evidence in loaded.evidence:
            if evidence.kind is EvidenceKind.NATIVE_RESULT:
                payload = Path(evidence.location).read_text(encoding="utf-8")
                assert "PASSWORD" not in payload
                assert str(infobase) not in payload

        verifier = OneCMcpTools(
            _settings(
                upstream=upstream,
                executable=executable,
                infobase=infobase,
                workspace=verify_workspace,
                evidence=diagnostics / "verify-adapter",
            )
        )
        verified = await verifier.dump_objects((_TARGET,), scope, controls)
        assert verified.status is OperationStatus.SUCCEEDED
        assert _MODULE in (verified.value or ())
        assert _MARKER in (verify_workspace / _MODULE.value).read_text(encoding="utf-8")
    finally:
        if verifier is not None:
            await verifier.close()
        if first is not None:
            await first.close()
        shutil.rmtree(run_root, ignore_errors=False)
