from __future__ import annotations

import hashlib
from pathlib import Path
from typing import cast

import pytest

from agent.discovery import DiscoveryEngine, DiscoveryRequest
from integrations.effective_configuration import ExistingExtensionInput
from integrations.effective_source import EffectiveSourceTools
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


class _BaseSource:
    def __init__(self, path: SourcePath, content: str) -> None:
        self.path = path
        self.content = content

    async def search_code(
        self, query: str, controls: object = None
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        matches: tuple[SearchMatch, ...] = ()
        for line_number, line in enumerate(self.content.splitlines(), start=1):
            if query.casefold() in line.casefold():
                matches += (SearchMatch(self.path, line, line_number),)
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=matches,
        )

    async def read_text(
        self, path: SourcePath, controls: object = None
    ) -> OperationResult[TextSnapshot]:
        del controls
        assert path == self.path
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(
                path,
                self.content,
                hashlib.sha256(self.content.encode("utf-8")).hexdigest(),
            ),
        )


def _extension(root: Path, name: str, value: str) -> ExistingExtensionInput:
    module = root / "CommonModules" / "Shared" / "Ext"
    module.mkdir(parents=True)
    (module / "Module.bsl").write_text(
        f"Процедура SharedSymbol() Экспорт\n    // {value}\nКонецПроцедуры\n",
        encoding="utf-8",
    )
    return ExistingExtensionInput(
        name,
        root,
        f"fixture:{name}",
        f"revision:{name}",
    )


def _tools(
    tmp_path: Path,
) -> tuple[EffectiveSourceTools, ExistingExtensionInput, ExistingExtensionInput]:
    base_path = SourcePath("CommonModules/Shared/Ext/Module.bsl")
    base = _BaseSource(
        base_path,
        "Процедура SharedSymbol() Экспорт\n    // base\nКонецПроцедуры\n",
    )
    alpha = _extension(tmp_path / "alpha", "Alpha", "alpha")
    beta = _extension(tmp_path / "beta", "Beta", "beta")
    return (
        EffectiveSourceTools(
            cast(OneCTools, base),
            extensions=(beta, alpha),
            base_origin="fixture:base",
            base_revision="revision:base",
        ),
        alpha,
        beta,
    )


@pytest.mark.asyncio
async def test_search_and_discovery_preserve_base_and_multiple_extension_ambiguity(
    tmp_path: Path,
) -> None:
    tools, alpha, beta = _tools(tmp_path)

    result = await tools.search_code("SharedSymbol")

    assert result.succeeded and result.value is not None
    assert {item.path.value for item in result.value} == {
        "CommonModules/Shared/Ext/Module.bsl",
        "Extensions/Alpha/CommonModules/Shared/Ext/Module.bsl",
        "Extensions/Beta/CommonModules/Shared/Ext/Module.bsl",
    }

    engine = DiscoveryEngine(
        cast(OneCTools, tools),
        source_origin="fixture:base",
        source_revision="revision:base",
        source_provenance=tools.source_provenance,
    )
    bundle = await engine.discover(DiscoveryRequest("Trace SharedSymbol", ("SharedSymbol",)))
    paths = {item.source_path.value for item in bundle.candidates}
    assert paths == {
        "CommonModules/Shared/Ext/Module.bsl",
        "Extensions/Alpha/CommonModules/Shared/Ext/Module.bsl",
        "Extensions/Beta/CommonModules/Shared/Ext/Module.bsl",
    }
    ambiguity = "\n".join(bundle.unresolved_questions)
    assert "matches multiple plausible resources" in ambiguity
    assert "main:CommonModule.Shared" in ambiguity
    assert "extension:Alpha:CommonModule.Shared" in ambiguity
    assert "extension:Beta:CommonModule.Shared" in ambiguity

    provenance = {item.provenance.path: item.provenance for item in bundle.snippets}
    assert provenance["CommonModules/Shared/Ext/Module.bsl"].origin == "fixture:base"
    assert provenance["CommonModules/Shared/Ext/Module.bsl"].revision == "revision:base"
    assert (
        provenance["Extensions/Alpha/CommonModules/Shared/Ext/Module.bsl"].origin
        == "fixture:Alpha"
    )
    assert alpha.source_fingerprint is not None
    assert (
        alpha.source_fingerprint
        in provenance["Extensions/Alpha/CommonModules/Shared/Ext/Module.bsl"].revision
    )
    assert (
        provenance["Extensions/Beta/CommonModules/Shared/Ext/Module.bsl"].origin
        == "fixture:Beta"
    )
    assert beta.source_fingerprint is not None
    assert (
        beta.source_fingerprint
        in provenance["Extensions/Beta/CommonModules/Shared/Ext/Module.bsl"].revision
    )


@pytest.mark.asyncio
async def test_existing_extension_read_is_bounded_and_immutable_for_mutations(
    tmp_path: Path,
) -> None:
    tools, _, _ = _tools(tmp_path)
    path = SourcePath("Extensions/Alpha/CommonModules/Shared/Ext/Module.bsl")

    read = await tools.read_text(path)
    write = await tools.write_text(path, "changed")
    load = await tools.load_changes((path,), OperationScope.full())

    assert read.succeeded and read.value is not None
    assert "alpha" in read.value.content
    assert read.value.path == path
    assert write.status is OperationStatus.FAILED
    assert write.failure is not None and "immutable" in write.failure.message
    assert load.status is OperationStatus.FAILED
    assert load.failure is not None and "immutable" in load.failure.message


@pytest.mark.asyncio
async def test_search_fails_closed_if_immutable_extension_snapshot_changes(tmp_path: Path) -> None:
    tools, alpha, _ = _tools(tmp_path)
    module = alpha.source_root / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    module.write_text("tampered", encoding="utf-8")

    result = await tools.search_code("SharedSymbol")

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert "immutable source changed" in result.failure.message
