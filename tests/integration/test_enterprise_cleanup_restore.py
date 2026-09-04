from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import integrations.enterprise._cc1c_lifecycle as lifecycle_module
import integrations.enterprise.cc1c_web as web_module
from integrations.enterprise._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner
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


@pytest.mark.asyncio
async def test_owned_apache_shutdown_retries_while_exact_process_is_still_exiting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    apache_root = tmp_path / "apache"
    httpd = apache_root / "bin" / "httpd.exe"
    httpd.parent.mkdir(parents=True)
    httpd.write_bytes(b"owned-httpd")
    settings = cast(Cc1cWebTestSettings, SimpleNamespace(apache_root=apache_root))

    class DelayedStopRunner:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, *_args: object, **_kwargs: object) -> TreeProcessOutcome:
            self.calls += 1
            if self.calls == 1:
                return TreeProcessOutcome(
                    started=True,
                    exit_code=2,
                    stdout=f"remaining_httpd path={httpd}",
                )
            return TreeProcessOutcome(started=True, exit_code=0)

    async def no_sleep(_seconds: float) -> None:
        return None

    runner = DelayedStopRunner()
    monkeypatch.setattr(lifecycle_module.shutil, "which", lambda _name: "powershell.exe")
    monkeypatch.setattr(lifecycle_module.asyncio, "sleep", no_sleep)

    assert await lifecycle_module.stop_apache(
        settings,
        cast(WindowsOwnedTreeRunner, runner),
        {},
    )
    assert runner.calls == 2
    assert not httpd.exists()
