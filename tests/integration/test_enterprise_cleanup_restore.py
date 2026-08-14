from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import integrations.enterprise.cc1c_web as web_module
from integrations.enterprise._cc1c_source import Cc1cWebTestSettings
from integrations.enterprise.cc1c_web import Cc1cWebTestBackend


@pytest.mark.asyncio
async def test_failed_runtime_restore_remains_unconfirmed_and_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    settings = cast(
        Cc1cWebTestSettings,
        SimpleNamespace(
            runtime_root=runtime,
            cc_skills_root=tmp_path / "pinned",
            apache_root=tmp_path / "apache",
            evidence_root=tmp_path / "evidence",
            onec_bin=tmp_path / "onec",
        ),
    )
    backend = Cc1cWebTestBackend(settings)
    assert backend._node == runtime / "node" / "node.exe"
    assert backend._child_env["PATH"].split(os.pathsep)[0] == str(runtime / "node")
    backend._runtime_restore_required = True
    attempts = 0

    def restore_once_then_succeed(runtime_root: Path, pinned_root: Path) -> bool:
        nonlocal attempts
        del runtime_root, pinned_root
        attempts += 1
        return attempts > 1

    monkeypatch.setattr(
        web_module,
        "restore_run_owned_web_runtime",
        restore_once_then_succeed,
    )

    assert not await backend._cleanup()
    assert backend._runtime_restore_required
    assert await backend._cleanup()
    assert not backend._runtime_restore_required
    assert attempts == 2
