from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import integrations.disposable_onec as disposable_onec
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings


def _owned_environment(tmp_path: Path) -> DisposableOneCEnvironment:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"fake")
    source = tmp_path / "source"
    source.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    (run / disposable_onec._MARKER).write_text(
        disposable_onec._MARKER_VALUE,
        encoding="ascii",
    )
    (run / "payload.txt").write_text("owned", encoding="utf-8")
    return DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            source,
            run,
            tmp_path / "evidence",
        )
    )


def _sharing_violation(path: Path) -> PermissionError:
    error = PermissionError(13, "sharing violation", str(path))
    error.winerror = disposable_onec._CLEANUP_SHARING_VIOLATION  # type: ignore[attr-defined]
    return error


def test_cleanup_retries_transient_windows_sharing_violation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _owned_environment(tmp_path)
    run = environment.settings.run_root
    real_rmtree = shutil.rmtree
    calls = 0

    def flaky_rmtree(path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            (run / disposable_onec._MARKER).unlink()
            raise _sharing_violation(path)
        real_rmtree(path)

    monkeypatch.setattr(disposable_onec.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(disposable_onec, "sleep", lambda _seconds: None)

    environment.cleanup()

    assert calls == 2
    assert not run.exists()


def test_cleanup_does_not_retry_other_permission_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _owned_environment(tmp_path)
    run = environment.settings.run_root
    error = PermissionError(13, "access denied", str(run))
    error.winerror = 5  # type: ignore[attr-defined]
    calls = 0

    def denied_rmtree(_path: Path) -> None:
        nonlocal calls
        calls += 1
        raise error

    monkeypatch.setattr(disposable_onec.shutil, "rmtree", denied_rmtree)

    with pytest.raises(PermissionError) as caught:
        environment.cleanup()

    assert caught.value is error
    assert calls == 1
    assert run.exists()
