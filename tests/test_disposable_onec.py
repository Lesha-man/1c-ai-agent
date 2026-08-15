from __future__ import annotations

from pathlib import Path

import pytest

from integrations.disposable_onec import (
    DisposableOneCEnvironment,
    DisposableOneCError,
    DisposableOneCSettings,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import (
    CapabilityName,
    EvidenceKind,
    EvidenceRef,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
)


class _Runner:
    def __init__(self) -> None:
        self.requests: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        args = request.arguments
        result = Path(args[args.index("/DumpResult") + 1])
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text("0", encoding="utf-8")
        if args[0] == "CREATEINFOBASE":
            raw = args[1]
            assert raw.startswith("File=") and raw.endswith(";")
            infobase = Path(raw[5:-1])
            infobase.mkdir(parents=True)
            (infobase / "1Cv8.1CD").write_bytes(b"fixture")
        return ProcessOutcome(True, 0, 0.01)


class _Updater:
    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        return OperationResult(
            CapabilityName.UPDATE_DATABASE,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            evidence=(
                EvidenceRef(
                    evidence_id="initial-update-native-result",
                    kind=EvidenceKind.NATIVE_RESULT,
                    location="artifacts/initial-update.result",
                ),
            ),
        )


def _settings(tmp_path: Path) -> DisposableOneCSettings:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    source = tmp_path / "source"
    source.mkdir()
    (source / "Configuration.xml").write_text("<MetaDataObject/>", encoding="utf-8")
    return DisposableOneCSettings(
        executable,
        source,
        tmp_path / "run",
        tmp_path / "evidence",
    )


@pytest.mark.asyncio
async def test_disposable_environment_creates_fresh_source_seeded_infobase(tmp_path: Path) -> None:
    runner = _Runner()
    environment = DisposableOneCEnvironment(
        _settings(tmp_path),
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )

    await environment.ensure(OperationControls(timeout_seconds=30))

    assert (environment.infobase_path / "1Cv8.1CD").is_file()
    assert [item.arguments[0] for item in runner.requests] == ["CREATEINFOBASE", "DESIGNER"]
    environment.cleanup()
    assert not environment.settings.run_root.exists()


@pytest.mark.asyncio
async def test_recreate_never_reuses_unknown_mutating_infobase(tmp_path: Path) -> None:
    runner = _Runner()
    environment = DisposableOneCEnvironment(
        _settings(tmp_path),
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )
    controls = OperationControls(timeout_seconds=30)
    await environment.ensure(controls)
    first = environment.infobase_path / "unknown-marker.txt"
    first.write_text("unknown", encoding="utf-8")

    await environment.recreate(controls)

    assert not first.exists()
    assert len(runner.requests) == 4
    assert (environment.infobase_path / "1Cv8.1CD").is_file()


@pytest.mark.asyncio
async def test_existing_owned_environment_is_validated_without_rebootstrap(tmp_path: Path) -> None:
    runner = _Runner()
    environment = DisposableOneCEnvironment(
        _settings(tmp_path),
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )
    controls = OperationControls(timeout_seconds=30)
    await environment.ensure(controls)
    count = len(runner.requests)

    await environment.ensure(controls)

    assert len(runner.requests) == count


def test_cleanup_refuses_unowned_or_linked_tree(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.run_root.mkdir()
    (settings.run_root / ".onec-ai-disposable-test").write_text(
        "onec-ai-disposable-test-v1\n",
        encoding="ascii",
    )
    infobase = settings.run_root / "infobase"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"fixture")
    target = tmp_path / "outside"
    target.mkdir()
    link = settings.run_root / "escape"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("host does not permit test symlink creation")
    environment = DisposableOneCEnvironment(
        settings,
        runner=_Runner(),
        cli_factory=lambda _settings: _Updater(),
    )

    with pytest.raises(DisposableOneCError, match="link"):
        environment.cleanup()

    assert target.is_dir()
