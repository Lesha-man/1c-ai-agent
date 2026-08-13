from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise._cc1c_lifecycle import (
    _configure_apache_server_root,
    child_environment,
)


def test_child_environment_excludes_unrelated_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret_name = "UNRELATED_SENSITIVE_TOKEN"
    monkeypatch.setenv(secret_name, "must-not-cross-enterprise-boundary")
    monkeypatch.setenv("PATH", "C:\\Windows\\System32")
    browser_root = tmp_path / "playwright-browsers"

    environment = child_environment(browser_root)

    assert secret_name not in environment
    assert environment["PLAYWRIGHT_BROWSERS_PATH"] == str(browser_root)
    assert environment["WEB_TEST_PRESERVE_CLIPBOARD"] == "0"
    assert environment["PATH"] == "C:\\Windows\\System32"


def test_run_owned_apache_server_root_is_rewritten(tmp_path: Path) -> None:
    apache_root = tmp_path / "apache-run"
    config = apache_root / "conf" / "httpd.conf"
    config.parent.mkdir(parents=True)
    config.write_text(
        'Define SRVROOT "c:/Apache24"\nListen 80\n',
        encoding="utf-8",
    )

    assert _configure_apache_server_root(apache_root)
    updated = config.read_text(encoding="utf-8")

    assert f'Define SRVROOT "{apache_root.as_posix()}"' in updated
    assert 'Define SRVROOT "c:/Apache24"' not in updated
