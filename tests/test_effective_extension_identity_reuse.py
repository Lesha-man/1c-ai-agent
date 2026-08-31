from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import NoReturn, cast

import pytest

from agent.runtime import RuntimeRunResult
from agent.runtime_store import TaskRunStore
from agent.state import TaskState
from integrations import effective_source as effective_source_module
from integrations.disposable_onec import (
    DisposableOneCEnvironment,
    DisposableOneCError,
    DisposableOneCSettings,
)
from integrations.effective_configuration import (
    ExistingExtensionInput,
    source_tree_fingerprint,
)
from integrations.effective_source import EffectiveSourceTools
from integrations.local_runtime_base import LocalRuntimeError, LocalRuntimeSession
from integrations.onec_mcp.source_search_index import PersistentSourceSearchIndex
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
)

NOW = "2026-08-31T12:00:00Z"
_MARKER = ".onec-ai-disposable-test"
_MARKER_VALUE = "onec-ai-disposable-test-v1\n"
_READY_MARKER = ".onec-ai-ready"
_READY_PREFIX = "onec-ai-disposable-test-ready-v2:"


class _BaseSource:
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


class _FailingValidationEnvironment:
    def validate_immutable_sources(self) -> NoReturn:
        raise DisposableOneCError("simulated immutable source drift")


class _TrapStore:
    def load_manifest(self) -> NoReturn:
        raise AssertionError("finalization must validate immutable sources before manifest access")


class _TrapWorkspace:
    def diff(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("finalization must validate immutable sources before workspace diff")


def _extension(root: Path) -> ExistingExtensionInput:
    module = root / "CommonModules" / "Shared" / "Ext"
    module.mkdir(parents=True)
    (module / "Module.bsl").write_text(
        "Процедура SharedSymbol() Экспорт\nКонецПроцедуры\n",
        encoding="utf-8",
    )
    return ExistingExtensionInput(
        "Existing",
        root,
        "fixture:Existing",
        "revision:Existing",
    )


def _settings(tmp_path: Path, extension: ExistingExtensionInput) -> DisposableOneCSettings:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    base = tmp_path / "base"
    base.mkdir()
    (base / "Configuration.xml").write_text("base", encoding="utf-8")
    return DisposableOneCSettings(
        executable,
        base,
        tmp_path / "run",
        tmp_path / "evidence",
        (extension,),
    )


def _write_ready_test(environment: DisposableOneCEnvironment) -> None:
    run = environment.settings.run_root
    run.mkdir()
    (run / _MARKER).write_text(_MARKER_VALUE, encoding="ascii")
    environment.infobase_path.mkdir()
    (environment.infobase_path / "1Cv8.1CD").write_bytes(b"fixture")
    payload = [item.manifest_payload() for item in environment.settings.preexisting_extensions]
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    ready = _READY_PREFIX + hashlib.sha256(encoded).hexdigest() + "\n"
    (run / _READY_MARKER).write_text(ready, encoding="ascii")


@pytest.mark.asyncio
async def test_trusted_effective_source_reuses_validated_identity_without_rehashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extension = _extension(tmp_path / "extension")
    calls = 0

    def unexpected_fingerprint(*_args: object, **_kwargs: object) -> str:
        nonlocal calls
        calls += 1
        raise AssertionError("trusted search/read must not fingerprint the whole extension tree")

    monkeypatch.setattr(effective_source_module, "source_tree_fingerprint", unexpected_fingerprint)
    monkeypatch.setattr(
        effective_source_module,
        "_source_index_root",
        lambda: tmp_path / "source-index",
    )
    tools = EffectiveSourceTools(
        cast(OneCTools, _BaseSource()),
        extensions=(extension,),
        base_origin="fixture:base",
        base_revision="revision:base",
        validated_extension_identity=True,
    )
    path = SourcePath("Extensions/Existing/CommonModules/Shared/Ext/Module.bsl")

    first = await tools.search_code("SharedSymbol")
    read = await tools.read_text(path)
    second = await tools.search_code("SharedSymbol")

    assert first.succeeded and second.succeeded
    assert read.succeeded and read.value is not None
    assert calls == 0


@pytest.mark.asyncio
async def test_trusted_extension_search_reuses_index_across_queries_and_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extension = _extension(tmp_path / "extension")
    cache = tmp_path / "source-index"
    monkeypatch.setattr(effective_source_module, "_source_index_root", lambda: cache)
    first = EffectiveSourceTools(
        cast(OneCTools, _BaseSource()),
        extensions=(extension,),
        base_origin="fixture:base",
        base_revision="revision:base",
        validated_extension_identity=True,
    )

    cold = await first.search_code("SharedSymbol")
    assert cold.succeeded and cold.value is not None
    assert [item.path.value for item in cold.value] == [
        "Extensions/Existing/CommonModules/Shared/Ext/Module.bsl"
    ]

    index = vars(first)["_extension_indexes"]["existing"]

    def unexpected_refresh(*, cancelled: object = None) -> object:
        del cancelled
        raise AssertionError("warm extension search must not refresh the source tree")

    monkeypatch.setattr(index, "refresh", unexpected_refresh)
    warm_same_task = await first.search_code("SharedSymbol")
    assert warm_same_task.succeeded and warm_same_task.value is not None
    assert len(warm_same_task.value) == 1

    def unexpected_read(_path: Path) -> str:
        raise AssertionError("same-fingerprint extension cache must not reread unchanged bytes")

    monkeypatch.setattr(
        PersistentSourceSearchIndex,
        "_read_text",
        staticmethod(unexpected_read),
    )
    second = EffectiveSourceTools(
        cast(OneCTools, _BaseSource()),
        extensions=(extension,),
        base_origin="fixture:base",
        base_revision="revision:base",
        validated_extension_identity=True,
    )
    warm_next_task = await second.search_code("SharedSymbol")
    assert warm_next_task.succeeded and warm_next_task.value is not None
    assert len(warm_next_task.value) == 1

    literal = await second.search_code("Shared.*Symbol")
    assert literal.succeeded
    assert literal.value == ()


@pytest.mark.asyncio
async def test_trusted_ready_test_reuses_identity_but_explicit_boundary_revalidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extension = _extension(tmp_path / "extension")
    environment = DisposableOneCEnvironment(
        _settings(tmp_path, extension),
        validated_extension_identity=True,
    )
    _write_ready_test(environment)
    calls = 0

    def unexpected_fingerprint(*_args: object, **_kwargs: object) -> str:
        nonlocal calls
        calls += 1
        raise AssertionError("trusted TEST readiness must not fingerprint the whole extension tree")

    monkeypatch.setattr(
        "integrations.disposable_onec.source_tree_fingerprint",
        unexpected_fingerprint,
    )
    created = await environment.ensure(OperationControls(timeout_seconds=1))

    assert not created
    assert calls == 0

    monkeypatch.setattr(
        "integrations.disposable_onec.source_tree_fingerprint",
        source_tree_fingerprint,
    )
    module = extension.source_root / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    module.write_text("tampered", encoding="utf-8")
    with pytest.raises(DisposableOneCError, match="source changed after capture"):
        environment.validate_immutable_sources()

    environment.cleanup()


def test_local_finalize_revalidates_extensions_before_workspace_diff() -> None:
    session = object.__new__(LocalRuntimeSession)
    session.environment = cast(DisposableOneCEnvironment, _FailingValidationEnvironment())
    session.store = cast(TaskRunStore, _TrapStore())
    session.workspace = cast(ResumableFilesystemWorkspace, _TrapWorkspace())
    state = TaskState.create(task_id="task-finalize", goal="test", created_at=NOW)

    with pytest.raises(LocalRuntimeError, match="before final report"):
        session.finalize(RuntimeRunResult(state, "complete"))
