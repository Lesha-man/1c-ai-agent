from __future__ import annotations

import json
import locale
import shlex
from pathlib import Path

import pytest

from integrations.infobase_intake import (
    ExtensionAttachmentState,
    InfobaseCredentials,
    InfobaseIntake,
    InfobaseIntakeError,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import OperationControls


def _command_file_arguments(path: Path) -> tuple[str, ...]:
    raw = path.read_bytes().decode(locale.getpreferredencoding(False) or "utf-8")
    tokens = shlex.split(raw, posix=False)
    return tuple(
        token[1:-1] if len(token) >= 2 and token.startswith('"') and token.endswith('"') else token
        for token in tokens
    )


class _Runner:
    def __init__(self, *, extensions: tuple[str, ...] = ()) -> None:
        self.extensions = extensions
        self.requests: list[ProcessRequest] = []
        self.semantic_arguments: list[tuple[str, ...]] = []
        self.command_paths: list[Path] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        assert request.arguments[0] == "/@"
        assert len(request.arguments) == 2
        command_path = Path(request.arguments[1])
        self.command_paths.append(command_path)
        assert command_path.is_file()
        arguments = _command_file_arguments(command_path)
        self.semantic_arguments.append(arguments)
        result = Path(arguments[arguments.index("/DumpResult") + 1])
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text("0", encoding="utf-8")
        destination = Path(arguments[arguments.index("/DumpConfigToFiles") + 1])
        if "-AllExtensions" in arguments:
            for name in self.extensions:
                source = destination / name
                source.mkdir()
                (source / "Configuration.xml").write_text(
                    f"<MetaDataObject extension='{name}'/>",
                    encoding="utf-8",
                )
        else:
            (destination / "Configuration.xml").write_text(
                "<MetaDataObject base='true'/>",
                encoding="utf-8",
            )
        return ProcessOutcome(True, 0, 0.01)


class _Inspector:
    def __init__(self, states: tuple[ExtensionAttachmentState, ...]) -> None:
        self.states = states
        self.calls: list[tuple[SelectedInfobase, InfobaseCredentials, tuple[str, ...]]] = []

    async def inspect(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        names: tuple[str, ...],
        controls: OperationControls,
    ) -> tuple[ExtensionAttachmentState, ...]:
        del controls
        self.calls.append((selected, credentials, names))
        return self.states


def _settings(tmp_path: Path) -> InfobaseIntakeSettings:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    return InfobaseIntakeSettings(
        executable,
        tmp_path / "capture",
        tmp_path / "evidence",
    )


def _file_infobase(
    tmp_path: Path,
    *,
    purpose: InfobasePurpose = InfobasePurpose.DEV_TEST,
) -> SelectedInfobase:
    root = tmp_path / "selected"
    root.mkdir()
    (root / "1Cv8.1CD").write_bytes(b"customer-data-must-not-change")
    return SelectedInfobase(
        "Developer TEST",
        purpose,
        InfobaseTransport.FILE,
        file_path=root,
    )


@pytest.mark.asyncio
async def test_file_infobase_capture_materializes_internal_source_without_mutating_selected_base(
    tmp_path: Path,
) -> None:
    selected = _file_infobase(tmp_path)
    assert selected.file_path is not None
    database = selected.file_path / "1Cv8.1CD"
    before = database.read_bytes()
    runner = _Runner()
    intake = InfobaseIntake(_settings(tmp_path), runner=runner)

    prepared = await intake.prepare(
        selected,
        InfobaseCredentials(),
        OperationControls(timeout_seconds=30),
    )

    assert database.read_bytes() == before
    assert (prepared.base_source_root / "Configuration.xml").is_file()
    assert prepared.extensions == ()
    assert prepared.source_revision == prepared.capture_fingerprint
    assert [arguments[1:3] for arguments in runner.semantic_arguments] == [
        ("/F", str(selected.file_path)),
        ("/F", str(selected.file_path)),
    ]
    assert "-AllExtensions" not in runner.semantic_arguments[0]
    assert "-AllExtensions" in runner.semantic_arguments[1]
    assert all(request.arguments[0] == "/@" for request in runner.requests)
    assert all(not path.exists() for path in runner.command_paths)
    assert intake.reopen() == prepared


@pytest.mark.asyncio
async def test_client_server_capture_keeps_credentials_out_of_process_arguments_and_manifest(
    tmp_path: Path,
) -> None:
    selected = SelectedInfobase(
        "Shared DEV",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.CLIENT_SERVER,
        client_server_ref="srv-1\\DevBase",
    )
    credentials = InfobaseCredentials("capture-user", "super-secret")
    runner = _Runner()
    intake = InfobaseIntake(_settings(tmp_path), runner=runner)

    prepared = await intake.prepare(
        selected,
        credentials,
        OperationControls(timeout_seconds=30),
    )

    assert all(
        arguments[1:3] == ("/S", "srv-1\\DevBase") for arguments in runner.semantic_arguments
    )
    assert all("/N" in arguments and "/P" in arguments for arguments in runner.semantic_arguments)
    assert all(
        "super-secret" not in argument and "capture-user" not in argument
        for request in runner.requests
        for argument in request.arguments
    )
    assert all(request.arguments[0] == "/@" for request in runner.requests)
    assert all(not path.exists() for path in runner.command_paths)
    persisted = prepared.manifest_path.read_text(encoding="utf-8")
    assert "super-secret" not in persisted
    assert "capture-user" not in persisted
    assert "srv-1" not in persisted
    assert repr(credentials) == "InfobaseCredentials(username='capture-user')"
    payload = json.loads(persisted)
    assert payload["selected_infobase"]["display_name"] == "Shared DEV"
    assert payload["selected_infobase"]["transport"] == "client_server"
    assert len(payload["selected_infobase"]["destination_identity"]) == 64


@pytest.mark.asyncio
async def test_production_selection_is_rejected_before_platform_process_start(
    tmp_path: Path,
) -> None:
    selected = _file_infobase(tmp_path, purpose=InfobasePurpose.PRODUCTION)
    runner = _Runner()
    intake = InfobaseIntake(_settings(tmp_path), runner=runner)

    with pytest.raises(InfobaseIntakeError, match="DEV/TEST"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    assert runner.requests == []
    assert not intake.settings.capture_root.exists()


@pytest.mark.asyncio
async def test_extension_capture_requires_authoritative_attachment_state(tmp_path: Path) -> None:
    selected = _file_infobase(tmp_path)
    intake = InfobaseIntake(_settings(tmp_path), runner=_Runner(extensions=("Existing",)))

    with pytest.raises(InfobaseIntakeError, match="attachment state"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    assert not intake.settings.capture_root.exists()


@pytest.mark.asyncio
async def test_extension_capture_binds_dumped_source_to_authoritative_attachment_state(
    tmp_path: Path,
) -> None:
    selected = _file_infobase(tmp_path)
    inspector = _Inspector((ExtensionAttachmentState("Existing", True, True),))
    intake = InfobaseIntake(
        _settings(tmp_path),
        runner=_Runner(extensions=("Existing",)),
        extension_inspector=inspector,
    )

    prepared = await intake.prepare(
        selected,
        InfobaseCredentials(),
        OperationControls(timeout_seconds=30),
    )

    assert [item.name for item in prepared.extensions] == ["Existing"]
    extension = prepared.extensions[0]
    assert extension.active
    assert extension.safe_mode
    assert extension.source_fingerprint is not None
    assert inspector.calls[0][2] == ("Existing",)
    assert intake.reopen().capture_fingerprint == prepared.capture_fingerprint


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "states",
    [
        (ExtensionAttachmentState("Existing", False, True),),
        (ExtensionAttachmentState("Existing", True, False),),
        (ExtensionAttachmentState("Different", True, True),),
    ],
)
async def test_unsupported_or_mismatched_extension_state_fails_closed(
    tmp_path: Path,
    states: tuple[ExtensionAttachmentState, ...],
) -> None:
    selected = _file_infobase(tmp_path)
    intake = InfobaseIntake(
        _settings(tmp_path),
        runner=_Runner(extensions=("Existing",)),
        extension_inspector=_Inspector(states),
    )

    with pytest.raises(InfobaseIntakeError):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    assert not intake.settings.capture_root.exists()


@pytest.mark.asyncio
async def test_reopen_detects_source_drift_without_recapturing_selected_infobase(
    tmp_path: Path,
) -> None:
    selected = _file_infobase(tmp_path)
    runner = _Runner()
    intake = InfobaseIntake(_settings(tmp_path), runner=runner)
    prepared = await intake.prepare(
        selected,
        InfobaseCredentials(),
        OperationControls(timeout_seconds=30),
    )
    call_count = len(runner.requests)
    (prepared.base_source_root / "Configuration.xml").write_text(
        "<MetaDataObject drift='true'/>",
        encoding="utf-8",
    )

    with pytest.raises(InfobaseIntakeError, match="changed after intake"):
        intake.reopen()

    assert len(runner.requests) == call_count


def test_cleanup_refuses_unowned_or_linked_capture(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.capture_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (settings.capture_root / "escape").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host does not permit test symlink creation")
    (settings.capture_root / ".onec-ai-infobase-capture").write_text(
        "onec-ai-infobase-capture-v1\n",
        encoding="ascii",
    )
    intake = InfobaseIntake(settings, runner=_Runner())

    with pytest.raises(InfobaseIntakeError, match="link"):
        intake.cleanup()

    assert outside.is_dir()


def test_credentials_validate_without_exposing_password() -> None:
    credentials = InfobaseCredentials("user", "secret")

    assert "secret" not in repr(credentials)
    with pytest.raises(ValueError, match="username"):
        InfobaseCredentials("", "secret")


@pytest.mark.asyncio
async def test_capture_state_cannot_live_inside_selected_file_infobase(tmp_path: Path) -> None:
    selected = _file_infobase(tmp_path)
    assert selected.file_path is not None
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    settings = InfobaseIntakeSettings(
        executable,
        selected.file_path / "capture",
        tmp_path / "evidence",
    )
    runner = _Runner()
    intake = InfobaseIntake(settings, runner=runner)

    with pytest.raises(InfobaseIntakeError, match="outside the selected"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    assert runner.requests == []
