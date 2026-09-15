from __future__ import annotations

import json
from pathlib import Path

import pytest

from integrations.infobase_extension_state import (
    _INFOBASE_SCOPE_INTERNAL,
    _POWERSHELL,
    PowerShellExtensionAttachmentInspector,
    create_product_infobase_intake,
)
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeError,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import OperationControls


class _Runner:
    def __init__(
        self,
        payload: dict[str, object],
        *,
        cancelled: bool = False,
        timed_out: bool = False,
        termination_confirmed: bool = True,
        exit_code: int | None = 0,
        stdout_truncated: bool = False,
        stderr_truncated: bool = False,
        stderr: str = "",
    ) -> None:
        self.payload = payload
        self.cancelled = cancelled
        self.timed_out = timed_out
        self.termination_confirmed = termination_confirmed
        self.exit_code = exit_code
        self.stdout_truncated = stdout_truncated
        self.stderr_truncated = stderr_truncated
        self.stderr = stderr
        self.requests: list[ProcessRequest] = []
        self.secret_paths: list[Path] = []
        self.script_paths: list[Path] = []
        self.secret_payloads: list[dict[str, object]] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        script_path = Path(request.arguments[-2])
        self.script_paths.append(script_path)
        assert script_path.read_text(encoding="utf-8-sig").strip() == _POWERSHELL
        secret_path = Path(request.arguments[-1])
        self.secret_paths.append(secret_path)
        self.secret_payloads.append(json.loads(secret_path.read_text(encoding="utf-8")))
        return ProcessOutcome(
            started=True,
            exit_code=self.exit_code,
            duration_seconds=0.01,
            stdout=json.dumps(self.payload, ensure_ascii=False),
            cancelled=self.cancelled,
            timed_out=self.timed_out,
            termination_confirmed=self.termination_confirmed,
            stdout_truncated=self.stdout_truncated,
            stderr_truncated=self.stderr_truncated,
            stderr=self.stderr,
        )


def _selected(tmp_path: Path) -> SelectedInfobase:
    root = tmp_path / "selected"
    root.mkdir()
    (root / "1Cv8.1CD").write_bytes(b"fixture")
    return SelectedInfobase(
        "Developer TEST",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=root,
    )


def _state(
    name: str = "Existing",
    *,
    active: bool = True,
    safe_mode_kind: str = "boolean",
    safe_mode: bool | None = True,
    safe_mode_profile: str | None = None,
    scope: str = "Infobase",
) -> dict[str, object]:
    return {
        "name": name,
        "active": active,
        "safe_mode_kind": safe_mode_kind,
        "safe_mode": safe_mode,
        "safe_mode_profile": safe_mode_profile,
        "scope": scope,
    }


@pytest.mark.asyncio
async def test_inspector_returns_exact_safe_attachment_state_without_command_line_credentials(
    tmp_path: Path,
) -> None:
    runner = _Runner({"schema_version": 1, "extensions": [_state()]})
    inspector = PowerShellExtensionAttachmentInspector(
        runner,
        powershell_executable=Path("powershell.exe"),
    )
    credentials = InfobaseCredentials("capture-user", "super-secret")
    selected = _selected(tmp_path)

    states = await inspector.inspect(
        selected,
        credentials,
        ("Existing",),
        OperationControls(timeout_seconds=30),
    )

    assert [(item.name, item.active, item.safe_mode) for item in states] == [
        ("Existing", True, True)
    ]
    request = runner.requests[0]
    assert request.arguments[:4] == (
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
    )
    assert request.arguments[4] == "-File"
    joined = "\n".join(request.arguments)
    assert "super-secret" not in joined
    assert "capture-user" not in joined
    assert selected.file_path is not None
    assert str(selected.file_path) not in joined
    secret_payload = runner.secret_payloads[0]
    assert secret_payload["username"] == "capture-user"
    assert secret_payload["password"] == "super-secret"
    assert secret_payload["transport"] == "file"
    assert runner.secret_paths
    assert all(not path.exists() for path in runner.secret_paths)
    assert all(not path.exists() for path in runner.script_paths)


@pytest.mark.asyncio
async def test_inspector_accepts_authoritative_infobase_scope_system_enum(tmp_path: Path) -> None:
    runner = _Runner(
        {
            "schema_version": 1,
            "extensions": [_state(scope=_INFOBASE_SCOPE_INTERNAL)],
        }
    )
    inspector = PowerShellExtensionAttachmentInspector(runner)

    states = await inspector.inspect(
        _selected(tmp_path),
        InfobaseCredentials(),
        ("Existing",),
        OperationControls(timeout_seconds=30),
    )

    assert [(item.name, item.active, item.safe_mode) for item in states] == [
        ("Existing", True, True)
    ]


@pytest.mark.asyncio
async def test_client_server_inspector_uses_same_typed_path(tmp_path: Path) -> None:
    runner = _Runner({"schema_version": 1, "extensions": [_state()]})
    inspector = PowerShellExtensionAttachmentInspector(runner)
    selected = SelectedInfobase(
        "Shared DEV",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.CLIENT_SERVER,
        client_server_ref="srv-1\\DevBase",
    )

    await inspector.inspect(
        selected,
        InfobaseCredentials(),
        ("Existing",),
        OperationControls(timeout_seconds=30),
    )

    payload = runner.secret_payloads[0]
    assert payload["transport"] == "client_server"
    assert payload["endpoint"] == "srv-1\\DevBase"
    joined = "\n".join(runner.requests[0].arguments)
    assert "srv-1" not in joined
    assert "DevBase" not in joined
    assert all(not path.exists() for path in runner.secret_paths)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (_state(active=False), "inactive"),
        (
            _state(
                safe_mode_kind="profile",
                safe_mode=None,
                safe_mode_profile="RestrictedProfile",
            ),
            "safe-mode",
        ),
        (_state(safe_mode=False), "safe-mode"),
        (_state(scope="DataArea"), "data-separation"),
    ],
)
async def test_inspector_rejects_attachment_state_runtime_cannot_reproduce(
    tmp_path: Path,
    entry: dict[str, object],
    message: str,
) -> None:
    runner = _Runner({"schema_version": 1, "extensions": [entry]})
    inspector = PowerShellExtensionAttachmentInspector(runner)

    with pytest.raises(InfobaseIntakeError, match=message):
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert all(not path.exists() for path in runner.secret_paths)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": 2, "extensions": []},
        {"schema_version": 1, "extensions": "bad"},
        {
            "schema_version": 1,
            "extensions": [_state("Existing"), _state("existing")],
        },
        {"schema_version": 1, "extensions": [_state("Different")]},
    ],
)
async def test_inspector_fails_closed_on_malformed_duplicate_or_mismatched_state(
    tmp_path: Path,
    payload: dict[str, object],
) -> None:
    runner = _Runner(payload)
    inspector = PowerShellExtensionAttachmentInspector(runner)

    with pytest.raises(InfobaseIntakeError):
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert all(not path.exists() for path in runner.secret_paths)


@pytest.mark.asyncio
async def test_inspector_reports_only_bounded_failure_phase(tmp_path: Path) -> None:
    runner = _Runner(
        {"schema_version": 1, "extensions": [_state()]},
        exit_code=1,
        stderr="sensitive details\\nextension-inspector:query\\nmore details",
    )
    inspector = PowerShellExtensionAttachmentInspector(runner)

    with pytest.raises(
        InfobaseIntakeError,
        match=r"extension-inspector:query, exit=1",
    ) as raised:
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert "sensitive details" not in str(raised.value)
    assert "more details" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner",
    [
        _Runner({"schema_version": 1, "extensions": [_state()]}, cancelled=True),
        _Runner({"schema_version": 1, "extensions": [_state()]}, timed_out=True),
        _Runner(
            {"schema_version": 1, "extensions": [_state()]},
            timed_out=True,
            termination_confirmed=False,
        ),
        _Runner({"schema_version": 1, "extensions": [_state()]}, exit_code=1),
        _Runner(
            {"schema_version": 1, "extensions": [_state()]},
            stdout_truncated=True,
        ),
        _Runner(
            {"schema_version": 1, "extensions": [_state()]},
            stderr_truncated=True,
        ),
    ],
)
async def test_inspector_requires_clean_bounded_process_completion(
    tmp_path: Path,
    runner: _Runner,
) -> None:
    inspector = PowerShellExtensionAttachmentInspector(runner)

    with pytest.raises(InfobaseIntakeError):
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert runner.secret_paths
    assert all(not path.exists() for path in runner.secret_paths)


@pytest.mark.asyncio
async def test_inspector_authoritatively_checks_empty_extension_set(tmp_path: Path) -> None:
    runner = _Runner({"schema_version": 1, "extensions": []})
    inspector = PowerShellExtensionAttachmentInspector(runner)

    states = await inspector.inspect(
        _selected(tmp_path),
        InfobaseCredentials(),
        (),
        OperationControls(timeout_seconds=30),
    )

    assert states == ()
    assert len(runner.requests) == 1
    assert all(not path.exists() for path in runner.secret_paths)


def test_script_uses_bilingual_late_bound_extension_api() -> None:
    assert "$connection.ConfigurationExtensions.Get()" not in _POWERSHELL
    for member in (
        "ConfigurationExtensions",
        "РасширенияКонфигурации",
        "Get",
        "Получить",
        "SafeMode",
        "БезопасныйРежим",
        "Scope",
        "ОбластьДействия",
        "ValueToStringInternal",
        "ЗначениеВСтрокуВнутр",
    ):
        assert member in _POWERSHELL


def test_script_uses_owned_process_exit_as_com_cleanup_boundary() -> None:
    assert "FinalReleaseComObject" not in _POWERSHELL
    assert "$connection = $null" in _POWERSHELL
    assert "$connector = $null" in _POWERSHELL


def test_product_factory_wires_repository_owned_inspector(tmp_path: Path) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    settings = InfobaseIntakeSettings(
        executable,
        tmp_path / "capture",
        tmp_path / "evidence",
    )

    intake = create_product_infobase_intake(
        settings,
        runner=_Runner({"schema_version": 1, "extensions": []}),
    )

    assert intake.settings == settings
