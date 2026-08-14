from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise._cc1c_lifecycle import (
    _configure_apache_server_root,
    child_environment,
    harden_run_owned_web_runtime,
    restore_run_owned_web_runtime,
)
from integrations.enterprise._cc1c_paths import runtime_matches_pinned_source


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
    assert environment["WEB_TEST_DISABLE_HOST_EXTENSIONS"] == "1"
    assert environment["WEB_TEST_HEADLESS"] == "1"
    assert environment["WEB_TEST_PRESERVE_CLIPBOARD"] == "0"
    assert not any(key.startswith("WEB_TEST_DIAGNOSTIC_") for key in environment)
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
    assert _configure_apache_server_root(apache_root)
    updated = config.read_text(encoding="utf-8")

    assert f'Define SRVROOT "{apache_root.as_posix()}"' in updated
    assert 'Define SRVROOT "c:/Apache24"' not in updated
    assert updated.count("ThreadStackSize 8388608") == 1
    assert "<IfModule mpm_winnt_module>" in updated


def test_run_owned_web_runtime_is_hardened_for_ci(tmp_path: Path) -> None:
    runtime_root = tmp_path / "enterprise-runtime"
    web_publish = runtime_root / "web-publish" / "web-publish.ps1"
    session = runtime_root / "web-test" / "engine" / "core" / "session.mjs"
    web_publish.parent.mkdir(parents=True)
    session.parent.mkdir(parents=True)
    web_publish.write_text(
        '$globalBlock = @"\nListen $Port\n"@\n'
        "$portCheck = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | "
        "Select-Object -First 1\n"
        'Write-Host "Запуск Apache..."\n'
        "Start-Process -FilePath $httpdExe -WorkingDirectory $ApachePath -WindowStyle Hidden\n",
        encoding="utf-8-sig",
    )
    session.write_text(
        "function findExtension(overridePath) {\n"
        "  if (overridePath) {\n"
        "    return overridePath;\n"
        "  }\n"
        "  const first = {\n"
        "    headless: false,\n"
        "    args: [\n"
        "          '--start-maximized',\n"
        "          '--disable-extensions-except=' + extPath,\n"
        "    ],\n"
        "  };\n"
        "  const second = {\n"
        "    headless: false,\n"
        "    args: ['--start-maximized'],\n"
        "  };\n"
        "}\n"
        "export async function disconnect() {\n"
        "  if (browser) {\n"
        "    await softDeadline(browser.close(), 10000, 'browser.close');\n"
        "    try { browser.browser?.()?.process?.()?.kill('SIGKILL'); } catch {}\n"
        "    try { browser.process?.()?.kill('SIGKILL'); } catch {}\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    assert harden_run_owned_web_runtime(runtime_root)
    assert harden_run_owned_web_runtime(runtime_root)

    publish_text = web_publish.read_text(encoding="utf-8-sig")
    session_text = session.read_text(encoding="utf-8")
    assert "Listen 127.0.0.1:$Port" in publish_text
    assert "\nListen $Port\n" not in publish_text
    assert "Where-Object { $_.State -eq 'Listen' }" in publish_text
    assert (
        "Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | "
        "Select-Object -First 1" not in publish_text
    )
    assert (
        "Start-Process -FilePath $httpdExe -WorkingDirectory $ApachePath -WindowStyle Hidden"
        in publish_text
    )
    assert session_text.count("headless: process.env.WEB_TEST_HEADLESS === '1'") == 2
    assert session_text.count("'--disable-gpu'") == 2
    assert "WEB_TEST_DISABLE_HOST_EXTENSIONS" in session_text
    assert "browser.close()" in session_text
    assert "kill('SIGKILL')" not in session_text
    assert session_text.count("no SIGKILL fallback") == 2


def test_hardened_runtime_is_restored_to_pinned_source(tmp_path: Path) -> None:
    pinned_root = tmp_path / "cc-1c-skills"
    runtime_root = tmp_path / "enterprise-runtime"
    source_publish = (
        pinned_root
        / ".claude"
        / "skills"
        / "web-publish"
        / "scripts"
        / "web-publish.ps1"
    )
    source_session = (
        pinned_root
        / ".claude"
        / "skills"
        / "web-test"
        / "scripts"
        / "engine"
        / "core"
        / "session.mjs"
    )
    runtime_publish = runtime_root / "web-publish" / "web-publish.ps1"
    runtime_session = runtime_root / "web-test" / "engine" / "core" / "session.mjs"

    publish_source = (
        '$globalBlock = @"\nListen $Port\n"@\n'
        "$portCheck = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | "
        "Select-Object -First 1\n"
    )
    session_source = (
        "function findExtension(overridePath) {\n"
        "  if (overridePath) {\n"
        "    return overridePath;\n"
        "  }\n"
        "  const first = {\n"
        "    headless: false,\n"
        "    args: [\n"
        "          '--start-maximized',\n"
        "          '--disable-extensions-except=' + extPath,\n"
        "    ],\n"
        "  };\n"
        "  const second = {\n"
        "    headless: false,\n"
        "    args: ['--start-maximized'],\n"
        "  };\n"
        "}\n"
        "export async function disconnect() {\n"
        "  if (browser) {\n"
        "    await softDeadline(browser.close(), 10000, 'browser.close');\n"
        "    try { browser.browser?.()?.process?.()?.kill('SIGKILL'); } catch {}\n"
        "    try { browser.process?.()?.kill('SIGKILL'); } catch {}\n"
        "  }\n"
        "}\n"
    )

    for path in (source_publish, source_session, runtime_publish, runtime_session):
        path.parent.mkdir(parents=True, exist_ok=True)
    source_publish.write_text(publish_source, encoding="utf-8-sig")
    source_session.write_text(session_source, encoding="utf-8")
    runtime_publish.write_bytes(source_publish.read_bytes())
    runtime_session.write_bytes(source_session.read_bytes())

    assert runtime_matches_pinned_source(pinned_root, runtime_root)
    assert harden_run_owned_web_runtime(runtime_root)
    assert not runtime_matches_pinned_source(pinned_root, runtime_root)

    assert restore_run_owned_web_runtime(runtime_root, pinned_root)
    assert runtime_publish.read_bytes() == source_publish.read_bytes()
    assert runtime_session.read_bytes() == source_session.read_bytes()
    assert runtime_matches_pinned_source(pinned_root, runtime_root)


def test_run_owned_web_runtime_hardening_fails_closed_on_unknown_layout(tmp_path: Path) -> None:
    runtime_root = tmp_path / "enterprise-runtime"
    web_publish = runtime_root / "web-publish" / "web-publish.ps1"
    session = runtime_root / "web-test" / "engine" / "core" / "session.mjs"
    web_publish.parent.mkdir(parents=True)
    session.parent.mkdir(parents=True)
    original_publish = "Listen $Port\n"
    original_session = "export const changedUpstreamShape = true;\n"
    web_publish.write_text(original_publish, encoding="utf-8-sig")
    session.write_text(original_session, encoding="utf-8")

    assert not harden_run_owned_web_runtime(runtime_root)
    assert web_publish.read_text(encoding="utf-8-sig") == original_publish
    assert session.read_text(encoding="utf-8") == original_session
