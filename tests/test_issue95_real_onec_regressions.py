from __future__ import annotations

from pathlib import Path

import pytest

from integrations.metadata_inspection import inspect_metadata_source
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.metadata_inspection import (
    MetadataInspectionError,
    MetadataInspectionFailureKind,
    MetadataInspectionRequest,
)
from tools.onec import (
    ConfigurationTarget,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)


class _SuccessfulRunner:
    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        result_path = Path(request.arguments[request.arguments.index("/DumpResult") + 1])
        log_path = Path(request.arguments[request.arguments.index("/Out") + 1])
        result_path.write_text("0", encoding="utf-8")
        log_path.write_text("ok", encoding="utf-8")
        return ProcessOutcome(True, 0, 0.1)


def _extension_adapter(tmp_path: Path) -> OneCExtensionAdapter:
    infobase = tmp_path / "ib"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"test")
    source = tmp_path / "extension"
    source.mkdir()
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"exe")
    return OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase,
            source,
            "TaskExtension",
            tmp_path / "evidence",
            executable,
            disposable_test_infobase=True,
        ),
        runner=_SuccessfulRunner(),
    )


@pytest.mark.asyncio
async def test_extension_dump_reports_the_authorized_metadata_target_scope(tmp_path: Path) -> None:
    adapter = _extension_adapter(tmp_path)
    target = ConfigurationTarget("Catalog", "GoldenItem")
    source = adapter.settings.source_root / "Catalogs" / "GoldenItem.xml"
    source.parent.mkdir()
    source.write_text("<Catalog />", encoding="utf-8")
    scope = OperationScope.partial((ResourceRef.from_target(target),))

    result = await adapter.dump_objects((target,), scope)

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value == (SourcePath("Catalogs/GoldenItem.xml"),)
    assert result.affected_resources == scope.resources


def _write_document(root: Path, form_xml: str) -> None:
    path = root / "Documents" / "Order.xml"
    path.parent.mkdir(parents=True)
    path.write_text(
        "<MetaDataObject><Document><Properties><Name>Order</Name></Properties>"
        f"<ChildObjects>{form_xml}</ChildObjects></Document></MetaDataObject>",
        encoding="utf-8",
    )


def test_metadata_inspection_accepts_scalar_adopted_form_reference(tmp_path: Path) -> None:
    _write_document(tmp_path, "<Form>ObjectForm</Form>")

    result = inspect_metadata_source(
        tmp_path,
        MetadataInspectionRequest(ConfigurationTarget("Document", "Order")),
        source_revision="adopted-extension",
    )

    assert result.forms == ("ObjectForm",)


def test_metadata_inspection_rejects_empty_scalar_form_reference(tmp_path: Path) -> None:
    _write_document(tmp_path, "<Form />")

    with pytest.raises(MetadataInspectionError) as exc_info:
        inspect_metadata_source(
            tmp_path,
            MetadataInspectionRequest(ConfigurationTarget("Document", "Order")),
            source_revision="broken-extension",
        )

    assert exc_info.value.kind is MetadataInspectionFailureKind.MALFORMED_SOURCE
