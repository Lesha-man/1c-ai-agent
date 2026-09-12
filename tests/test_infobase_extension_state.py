from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from integrations.infobase_extension_state import (
    AgentModeExtensionAttachmentInspector,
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
        self.secret_payloads: list[dict[str, object]] = []
        self.agent_roots: list[Path] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        agent_root = Path(request.arguments[-2])
        secret_path = Path(request.arguments[-1])
        self.agent_roots.append(agent_root)
        self.secret_paths.append(secret_path)
        self.secret_payloads.append(json.loads(secret_path.read_text(encoding="utf-8")))
        return ProcessOutcome(
            started=True,
            exit_code=self.exit_code,
            duration_seconds=0.01,
            stdout=json.dumps(self.payload, ensure_ascii=False),
            stderr=self.stderr,
            cancelled=self.cancelled,
            timed_out=self.timed_out,
            termination_confirmed=self.termination_confirmed,
            stdout_truncated=self.stdout_truncated,
            stderr_truncated=self.stderr_truncated,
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
    unsafe_action_protection: bool | None = True,
    scope: str = "Infobase",
) -> dict[str, object]:
    return {
        "name": name,
        "active": active,
        "safe_mode_kind": safe_mode_kind,
        "safe_mode": safe_mode,
        "safe_mode_profile": safe_mode_profile,
        "unsafe_action_protection": unsafe_action_protection,
        "scope": scope,
    }


@pytest.mark.asyncio
async def test_inspector_uses_owned_agent_helper_without_command_line_credentials(
    tmp_path: Path,
) -> None:
    runner = _Runner({"schema_version": 1, "extensions": [_state()]})
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)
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
    assert request.executable == Path(sys.executable)
    assert request.arguments[:2] == ("-m", "integrations.infobase_agent_query")
    joined = "\n".join(request.arguments)
    assert "super-secret" not in joined
    assert "capture-user" not in joined
    assert selected.file_path is not None
    assert str(selected.file_path) not in joined
    assert "powershell" not in joined.casefold()
    assert "comconnector" not in joined.casefold()
    secret_payload = runner.secret_payloads[0]
    assert secret_payload["username"] == "capture-user"
    assert secret_payload["password"] == "super-secret"
    assert secret_payload["transport"] == "file"
    assert runner.secret_paths
    assert all(not path.exists() for path in runner.secret_paths)
    assert runner.agent_roots
    assert all(not path.exists() for path in runner.agent_roots)


@pytest.mark.asyncio
async def test_client_server_inspector_uses_same_typed_agent_path(tmp_path: Path) -> None:
    runner = _Runner({"schema_version": 1, "extensions": [_state()]})
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)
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
    assert runner.agent_roots
    assert all(not path.exists() for path in runner.agent_roots)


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
        (_state(unsafe_action_protection=False), "unsafe-action"),
        (_state(scope="DataArea"), "data-separation"),
    ],
)
async def test_inspector_rejects_attachment_state_runtime_cannot_reproduce(
    tmp_path: Path,
    entry: dict[str, object],
    message: str,
) -> None:
    runner = _Runner({"schema_version": 1, "extensions": [entry]})
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)

    with pytest.raises(InfobaseIntakeError, match=message):
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert all(not path.exists() for path in runner.secret_paths)
    assert runner.agent_roots
    assert all(not path.exists() for path in runner.agent_roots)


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
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)

    with pytest.raises(InfobaseIntakeError):
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert all(not path.exists() for path in runner.secret_paths)
    assert runner.agent_roots
    assert all(not path.exists() for path in runner.agent_roots)


@pytest.mark.asyncio
async def test_inspector_reports_only_allowlisted_helper_stage(tmp_path: Path) -> None:
    runner = _Runner(
        {"schema_version": 1, "extensions": [_state()]},
        exit_code=1,
        stderr="untrusted detail\nagent-query-error:extension-properties\n",
    )
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)

    with pytest.raises(InfobaseIntakeError, match="helper stage: extension-properties") as captured:
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert "untrusted detail" not in str(captured.value)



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
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)

    with pytest.raises(InfobaseIntakeError):
        await inspector.inspect(
            _selected(tmp_path),
            InfobaseCredentials(),
            ("Existing",),
            OperationControls(timeout_seconds=30),
        )

    assert runner.secret_paths
    assert all(not path.exists() for path in runner.secret_paths)
    assert runner.agent_roots
    assert all(not path.exists() for path in runner.agent_roots)


@pytest.mark.asyncio
async def test_inspector_preserves_primary_failure_when_owned_cleanup_also_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _Runner(
        {"schema_version": 1, "extensions": [_state()]},
        cancelled=True,
    )
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    inspector = AgentModeExtensionAttachmentInspector(executable, runner)

    def _fail_cleanup(path: Path) -> None:
        del path
        raise OSError("simulated cleanup failure")

    with monkeypatch.context() as cleanup_patch:
        cleanup_patch.setattr(shutil, "rmtree", _fail_cleanup)
        with pytest.raises(InfobaseIntakeError, match="cancelled") as captured:
            await inspector.inspect(
                _selected(tmp_path),
                InfobaseCredentials(),
                ("Existing",),
                OperationControls(timeout_seconds=30),
            )

    assert any(
        "Agent Mode state cleanup also failed: OSError" in note
        for note in getattr(captured.value, "__notes__", ())
    )
    for root in runner.agent_roots:
        shutil.rmtree(root, ignore_errors=True)


def test_product_factory_wires_repository_owned_agent_inspector(tmp_path: Path) -> None:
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
