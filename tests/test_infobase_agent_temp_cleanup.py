from __future__ import annotations

from pathlib import Path

import pytest

from integrations.infobase_extension_state import AgentModeExtensionAttachmentInspector
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeError,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from tools.onec import OperationControls


@pytest.mark.asyncio
async def test_inspector_removes_staged_secret_when_agent_root_creation_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    staged_secret = tmp_path / "staged-secret.json"
    staged_secret.write_text("sensitive", encoding="utf-8")
    selected = SelectedInfobase(
        "Developer TEST",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=tmp_path / "selected",
    )

    def _staged(*args: object) -> Path:
        del args
        return staged_secret

    def _fail_mkdtemp(*args: object, **kwargs: object) -> str:
        del args, kwargs
        raise OSError("simulated temp-root failure")

    monkeypatch.setattr("integrations.infobase_extension_state._stage_secret_payload", _staged)
    monkeypatch.setattr("integrations.infobase_extension_state.tempfile.mkdtemp", _fail_mkdtemp)
    inspector = AgentModeExtensionAttachmentInspector(executable)

    with pytest.raises(InfobaseIntakeError, match="transient 1C Agent Mode state"):
        await inspector.inspect(
            selected,
            InfobaseCredentials("capture-user", "super-secret"),
            (),
            OperationControls(timeout_seconds=30),
        )

    assert not staged_secret.exists()
