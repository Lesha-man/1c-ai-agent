from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from integrations.onec_mcp import OneCMcpTools, materialize_onec_mcp
from tests.integration.test_executor_onec_integration import (
    FIXTURE,
    ROOT,
    _mcp_settings,
    _require_windows_onec,
    _run_setup_phase,
)
from tools.metadata_inspection import MetadataInspectionRequest
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OperationControls,
    OperationScope,
    ResourceRef,
    SourcePath,
)

TARGET = ConfigurationTarget("Catalog", "GoldenItem")
SOURCE = SourcePath("Catalogs/GoldenItem.xml")


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_real_onec_export_matches_normalized_metadata_inspection() -> None:
    executable = _require_windows_onec()
    run_root = ROOT / ".tmp-integration" / f"metadata-inspection-{uuid4().hex}"
    fixture_source = run_root / "fixture-source"
    mcp_root = run_root / "onec-mcp"
    source_root = run_root / "workspace"
    infobase = run_root / "infobase"
    seed = run_root / "seed-infobase"
    evidence = run_root / "mcp-evidence"
    run_root.mkdir(parents=True, exist_ok=False)
    shutil.copytree(FIXTURE, fixture_source)
    source_root.mkdir()
    mcp: OneCMcpTools | None = None
    try:
        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed};"],
            run_root,
            "create-infobase",
        )
        seed.rename(infobase)
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(fixture_source),
                "-Format",
                "Hierarchical",
            ],
            run_root,
            "load-fixture",
        )

        materialize_onec_mcp(mcp_root)
        mcp = OneCMcpTools(
            _mcp_settings(
                upstream=mcp_root,
                executable=executable,
                infobase=infobase,
                workspace=source_root,
                evidence=evidence,
            ),
            source_revision="real-onec-export",
        )
        manifest = await mcp.probe_capabilities(OperationControls(timeout_seconds=60))
        manifest.require(CapabilityName.DUMP_OBJECTS)
        mcp.capabilities().require(CapabilityName.INSPECT_METADATA)

        scope = OperationScope.partial((ResourceRef.from_target(TARGET),))
        dumped = await mcp.dump_objects(
            (TARGET,),
            scope,
            OperationControls(timeout_seconds=60),
        )
        assert dumped.succeeded
        assert dumped.value is not None and SOURCE in dumped.value
        exported = source_root / SOURCE.value
        expected_sha = hashlib.sha256(exported.read_bytes()).hexdigest()
        before = {
            item.relative_to(source_root).as_posix(): item.read_bytes()
            for item in sorted(source_root.rglob("*"))
            if item.is_file()
        }

        result = await mcp.inspect_metadata(
            MetadataInspectionRequest(TARGET),
            OperationControls(timeout_seconds=30),
        )

        assert result.succeeded
        assert result.value is not None
        assert result.value.target == TARGET
        assert result.value.provenance.source_path == SOURCE
        assert result.value.provenance.source_revision == "real-onec-export"
        assert result.value.provenance.source_sha256 == expected_sha
        assert {
            item.relative_to(source_root).as_posix(): item.read_bytes()
            for item in sorted(source_root.rglob("*"))
            if item.is_file()
        } == before
    finally:
        if mcp is not None:
            await mcp.close()
        if run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)
