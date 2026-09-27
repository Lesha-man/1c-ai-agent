from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from integrations.disposable_onec import (
    DisposableOneCEnvironment,
    DisposableOneCError,
    DisposableOneCSettings,
)
from integrations.effective_configuration import ExistingExtensionInput
from integrations.onec_cli.check_profile import ConfigurationCheckProfile
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionSettings
from tools.onec import (
    CapabilityName,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
)


class _Runner:
    def __init__(self) -> None:
        self.requests: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        args = request.arguments
        result_path = Path(args[args.index("/DumpResult") + 1])
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text("0", encoding="utf-8")
        if args[0] == "CREATEINFOBASE":
            raw = args[1]
            infobase = Path(raw.removeprefix("File=").removesuffix(";"))
            infobase.mkdir(parents=True)
            (infobase / "1Cv8.1CD").write_bytes(b"fixture")
        return ProcessOutcome(True, 0, 0.01)


class _Updater:
    async def check_configuration(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        return _success(CapabilityName.CHECK_CONFIGURATION)

    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        return _success(CapabilityName.UPDATE_DATABASE)


class _ExtensionRestorer:
    def __init__(
        self,
        settings: OneCExtensionSettings,
        events: list[str],
        *,
        fail_phase: str | None = None,
    ) -> None:
        self._name = settings.extension_name
        self._events = events
        self._fail_phase = fail_phase

    async def reload_source(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        return self._record("load", CapabilityName.LOAD_CHANGES)

    async def check_configuration(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        phase = "verify" if self._events.count(f"{self._name}:check") else "check"
        self._events.append(f"{self._name}:check")
        if self._fail_phase == phase:
            return _failed(CapabilityName.CHECK_CONFIGURATION)
        return _success(CapabilityName.CHECK_CONFIGURATION)

    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        return self._record("update", CapabilityName.UPDATE_DATABASE)

    def _record(self, phase: str, capability: CapabilityName) -> OperationResult[None]:
        self._events.append(f"{self._name}:{phase}")
        if self._fail_phase == phase:
            return _failed(capability)
        return _success(capability)


class _CancellingExtensionRestorer:
    def __init__(self, settings: OneCExtensionSettings, events: list[str]) -> None:
        self._name = settings.extension_name
        self._events = events

    async def reload_source(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        self._events.append(f"{self._name}:load")
        return _cancelled(CapabilityName.LOAD_CHANGES)

    async def check_configuration(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        raise AssertionError("cancelled extension restore must not continue to CheckConfig")

    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        raise AssertionError("cancelled extension restore must not continue to UpdateDBCfg")


def _success(capability: CapabilityName) -> OperationResult[None]:
    evidence: tuple[EvidenceRef, ...] = ()
    if capability in {
        CapabilityName.LOAD_CHANGES,
        CapabilityName.CHECK_CONFIGURATION,
        CapabilityName.UPDATE_DATABASE,
    }:
        evidence = (
            EvidenceRef(
                f"fixture-{capability.value}",
                EvidenceKind.NATIVE_RESULT,
                f"fixture://{capability.value}",
            ),
        )
    return OperationResult(
        capability,
        OperationStatus.SUCCEEDED,
        0.01,
        OperationScope.full(),
        evidence=evidence,
    )


def _failed(capability: CapabilityName) -> OperationResult[None]:
    failure_kind = {
        CapabilityName.LOAD_CHANGES: FailureKind.LOAD,
        CapabilityName.CHECK_CONFIGURATION: FailureKind.CONFIGURATION_CHECK,
        CapabilityName.UPDATE_DATABASE: FailureKind.DATABASE_UPDATE,
    }[capability]
    return OperationResult(
        capability,
        OperationStatus.FAILED,
        0.01,
        OperationScope.full(),
        failure=OperationFailure(
            failure_kind,
            "simulated extension restore failure",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _cancelled(capability: CapabilityName) -> OperationResult[None]:
    return OperationResult(
        capability,
        OperationStatus.CANCELLED,
        0.01,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.CANCELLED,
            "simulated extension restore cancellation",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _source(root: Path, value: str) -> Path:
    root.mkdir(parents=True)
    (root / "Configuration.xml").write_text(value, encoding="utf-8")
    return root


def _extension(root: Path, name: str, value: str) -> ExistingExtensionInput:
    return ExistingExtensionInput(
        name,
        _source(root, value),
        f"fixture:{name}",
        f"revision:{name}",
    )


def _settings(
    tmp_path: Path,
    extensions: tuple[ExistingExtensionInput, ...],
) -> DisposableOneCSettings:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    source = _source(tmp_path / "base", "base")
    return DisposableOneCSettings(
        executable,
        source,
        tmp_path / "run",
        tmp_path / "evidence",
        extensions,
    )


@pytest.mark.asyncio
async def test_existing_extension_restore_inherits_base_check_profile(tmp_path: Path) -> None:
    alpha = _extension(tmp_path / "private-alpha", "Alpha", "alpha")
    captured: list[ConfigurationCheckProfile] = []
    settings = _settings(tmp_path, (alpha,))
    settings = DisposableOneCSettings(
        settings.onec_executable,
        settings.source_root,
        settings.run_root,
        settings.evidence_root,
        settings.preexisting_extensions,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
    )

    def extension_factory(item: OneCExtensionSettings) -> _ExtensionRestorer:
        captured.append(item.configuration_check_profile)
        return _ExtensionRestorer(item, [])

    environment = DisposableOneCEnvironment(
        settings,
        runner=_Runner(),
        cli_factory=lambda _settings: _Updater(),
        extension_factory=extension_factory,
    )

    await environment.ensure(OperationControls(timeout_seconds=30))

    assert captured == [ConfigurationCheckProfile.SERVER]
    environment.cleanup()


@pytest.mark.asyncio
async def test_fresh_test_restores_all_existing_extensions_in_deterministic_order(
    tmp_path: Path,
) -> None:
    beta = _extension(tmp_path / "private-beta", "Beta", "beta")
    alpha = _extension(tmp_path / "private-alpha", "Alpha", "alpha")
    events: list[str] = []
    settings = _settings(tmp_path, (beta, alpha))
    environment = DisposableOneCEnvironment(
        settings,
        runner=_Runner(),
        cli_factory=lambda _settings: _Updater(),
        extension_factory=lambda item: _ExtensionRestorer(item, events),
    )

    created = await environment.ensure(OperationControls(timeout_seconds=30))

    assert created
    assert [item.name for item in settings.preexisting_extensions] == ["Alpha", "Beta"]
    assert events == [
        "Alpha:load",
        "Alpha:check",
        "Alpha:update",
        "Alpha:check",
        "Beta:load",
        "Beta:check",
        "Beta:update",
        "Beta:check",
    ]
    environment.cleanup()


@pytest.mark.asyncio
async def test_extension_restore_failure_deletes_partial_owned_test(tmp_path: Path) -> None:
    alpha = _extension(tmp_path / "private-alpha", "Alpha", "alpha")
    beta = _extension(tmp_path / "private-beta", "Beta", "beta")
    events: list[str] = []
    environment = DisposableOneCEnvironment(
        _settings(tmp_path, (alpha, beta)),
        runner=_Runner(),
        cli_factory=lambda _settings: _Updater(),
        extension_factory=lambda item: _ExtensionRestorer(
            item,
            events,
            fail_phase="update" if item.extension_name == "Beta" else None,
        ),
    )

    with pytest.raises(DisposableOneCError, match="Beta.*UpdateDBCfg"):
        await environment.ensure(OperationControls(timeout_seconds=30))

    assert not environment.settings.run_root.exists()
    assert events[-1] == "Beta:update"


@pytest.mark.asyncio
async def test_extension_restore_cancellation_deletes_partial_owned_test(tmp_path: Path) -> None:
    alpha = _extension(tmp_path / "private-alpha", "Alpha", "alpha")
    beta = _extension(tmp_path / "private-beta", "Beta", "beta")
    events: list[str] = []
    environment = DisposableOneCEnvironment(
        _settings(tmp_path, (alpha, beta)),
        runner=_Runner(),
        cli_factory=lambda _settings: _Updater(),
        extension_factory=lambda item: (
            _CancellingExtensionRestorer(item, events)
            if item.extension_name == "Beta"
            else _ExtensionRestorer(item, events)
        ),
    )

    with pytest.raises(asyncio.CancelledError, match="Beta"):
        await environment.ensure(OperationControls(timeout_seconds=30))

    assert events == [
        "Alpha:load",
        "Alpha:check",
        "Alpha:update",
        "Alpha:check",
        "Beta:load",
    ]
    assert not environment.settings.run_root.exists()


@pytest.mark.asyncio
async def test_ready_test_is_invalidated_when_immutable_extension_source_changes(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path / "private-alpha", "alpha")
    alpha = ExistingExtensionInput("Alpha", source, "fixture:Alpha", "revision:Alpha")
    events: list[str] = []
    environment = DisposableOneCEnvironment(
        _settings(tmp_path, (alpha,)),
        runner=_Runner(),
        cli_factory=lambda _settings: _Updater(),
        extension_factory=lambda item: _ExtensionRestorer(item, events),
    )
    controls = OperationControls(timeout_seconds=30)
    await environment.ensure(controls)
    (source / "Configuration.xml").write_text("tampered", encoding="utf-8")

    with pytest.raises(DisposableOneCError, match="source changed after capture"):
        await environment.ensure(controls)

    assert not environment.settings.run_root.exists()


def test_settings_reject_existing_extension_source_inside_owned_runtime_paths(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    base = _source(tmp_path / "base", "base")
    evidence = tmp_path / "evidence"
    extension = _extension(evidence / "extension", "Existing", "extension")

    with pytest.raises(ValueError, match="outside the evidence root"):
        DisposableOneCSettings(
            executable,
            base,
            tmp_path / "run",
            evidence,
            (extension,),
        )


def test_settings_reject_base_alias_that_contains_extension_source(tmp_path: Path) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    base = _source(tmp_path / "base-with-extension", "base")
    extension = _extension(base / "existing-extension", "Existing", "extension")
    alias = tmp_path / "base-alias"
    try:
        alias.symlink_to(base, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation is unavailable")

    with pytest.raises(ValueError, match="separate from the base source"):
        DisposableOneCSettings(
            executable,
            alias,
            tmp_path / "run",
            tmp_path / "evidence",
            (extension,),
        )
