from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from integrations import local_runtime_base
from integrations.cc_1c_skills.support_policy import SupportedMetadataPolicyRunner
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import OperationControls


class _InspectingRunner:
    def __init__(self) -> None:
        self.calls: list[ProcessRequest] = []
        self.policy_payloads: list[object] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.calls.append(request)
        if request.cwd is not None:
            project = request.cwd / ".v8-project.json"
            if project.is_file():
                self.policy_payloads.append(json.loads(project.read_text(encoding="utf-8")))
        return ProcessOutcome(True, 0, 0.01, stderr="[support-guard] warning")


def _request(cwd: Path) -> ProcessRequest:
    return ProcessRequest(
        Path("powershell.exe"),
        ("-File", "meta-edit.ps1", "-Operation", "add-attribute"),
        cwd=cwd,
    )


@pytest.mark.asyncio
async def test_authorized_direct_edit_uses_ephemeral_warn_policy(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    original_cwd = tmp_path / "skill"
    original_cwd.mkdir()
    inner = _InspectingRunner()
    runner = SupportedMetadataPolicyRunner(
        inner,
        source,
        allow_supported_direct_edit=lambda: True,
    )

    result = await runner.run(_request(original_cwd), OperationControls(timeout_seconds=10.0))

    assert result.exit_code == 0
    assert result.stderr == "[support-guard] warning"
    assert len(inner.calls) == 1
    policy_cwd = inner.calls[0].cwd
    assert policy_cwd is not None and policy_cwd != original_cwd
    assert inner.policy_payloads == [
        {
            "databases": [
                {
                    "configSrc": str(source.resolve()),
                    "editingAllowedCheck": "warn",
                }
            ]
        }
    ]
    assert not policy_cwd.exists()
    assert not (source / ".v8-project.json").exists()


@pytest.mark.asyncio
async def test_unauthorized_edit_preserves_pinned_default_guard_context(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    original_cwd = tmp_path / "skill"
    original_cwd.mkdir()
    inner = _InspectingRunner()
    runner = SupportedMetadataPolicyRunner(
        inner,
        source,
        allow_supported_direct_edit=lambda: False,
    )

    await runner.run(_request(original_cwd), OperationControls(timeout_seconds=10.0))

    assert len(inner.calls) == 1
    assert inner.calls[0].cwd == original_cwd
    assert inner.policy_payloads == []


@pytest.mark.asyncio
async def test_policy_callback_failure_fails_closed(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    original_cwd = tmp_path / "skill"
    original_cwd.mkdir()
    inner = _InspectingRunner()

    def broken_policy() -> bool:
        raise RuntimeError("policy state unavailable")

    runner = SupportedMetadataPolicyRunner(
        inner,
        source,
        allow_supported_direct_edit=broken_policy,
    )

    await runner.run(_request(original_cwd), OperationControls(timeout_seconds=10.0))

    assert inner.calls[0].cwd == original_cwd
    assert inner.policy_payloads == []


def test_runtime_form_authoring_uses_supported_direct_edit_policy() -> None:
    source = inspect.getsource(local_runtime_base._build_effective_session)
    form_wiring = source.split("forms = PinnedFormEditor(", 1)[1].split("environment =", 1)[0]

    assert "SupportedMetadataPolicyRunner(" in form_wiring
    assert "_metadata_supported_direct_edit_allowed(" in form_wiring
