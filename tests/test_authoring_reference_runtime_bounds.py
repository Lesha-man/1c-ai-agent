from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from agent.authoring_references import AuthoringReferenceStage, AuthoringReferenceTarget
from integrations.runtime_authoring_references import RuntimeAuthoringReferences
from tools.onec import (
    CapabilityName,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)

_TARGET = SourcePath("CommonModules/Target/Ext/Module.bsl")
_TARGET_CONTENT = "Процедура Цель()\nКонецПроцедуры\n"
_TARGET_SHA = hashlib.sha256(_TARGET_CONTENT.encode()).hexdigest()


class _BlockingSearchTools:
    def __init__(self) -> None:
        self.searches = 0

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        self.searches += 1
        await asyncio.Event().wait()
        raise AssertionError("blocked reference search unexpectedly resumed")

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        assert path == _TARGET
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=TextSnapshot(_TARGET, _TARGET_CONTENT, _TARGET_SHA),
        )

    def source_provenance(self, path: SourcePath) -> tuple[str, str]:
        assert path == _TARGET
        return "fixture", "revision"


class _EmptySearchTools:
    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=(),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        assert path == _TARGET
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=TextSnapshot(_TARGET, _TARGET_CONTENT, _TARGET_SHA),
        )

    def source_provenance(self, path: SourcePath) -> tuple[str, str]:
        assert path == _TARGET
        return "fixture", "revision"


def _target() -> tuple[AuthoringReferenceTarget, ...]:
    return (AuthoringReferenceTarget(_TARGET, _TARGET_SHA),)


@pytest.mark.asyncio
async def test_reference_collection_uses_one_overall_timeout_for_search_fanout() -> None:
    tools = _BlockingSearchTools()
    provider = RuntimeAuthoringReferences(
        tools,
        controls=OperationControls(timeout_seconds=0.02),
    )

    bundle = await asyncio.wait_for(
        provider.collect(
            stage=AuthoringReferenceStage.INITIAL,
            goal="Использовать ПроверитьЗаказ ПроверитьОстатки ПроверитьСклад ПроверитьДату",
            targets=_target(),
        ),
        timeout=1.0,
    )

    assert tools.searches == 1
    assert bundle.references == ()
    assert bundle.truncated is True


@pytest.mark.asyncio
async def test_reference_telemetry_persistence_runs_through_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    async def fake_to_thread(function: Any, /, *args: Any, **kwargs: Any) -> Any:
        calls.append(getattr(function, "__name__", type(function).__name__))
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)
    provider = RuntimeAuthoringReferences(
        _EmptySearchTools(),
        controls=OperationControls(timeout_seconds=1),
        evidence_root=tmp_path,
    )

    bundle = await provider.collect(
        stage=AuthoringReferenceStage.REPAIR,
        goal="Исправить ПроверитьЗаказ",
        targets=_target(),
    )

    assert bundle.references == ()
    assert calls == ["_record"]
    telemetry = json.loads((tmp_path / "authoring-references.json").read_text(encoding="utf-8"))
    assert telemetry["runs"][0]["stage"] == AuthoringReferenceStage.REPAIR.value
    assert telemetry["runs"][0]["reference_count"] == 0
