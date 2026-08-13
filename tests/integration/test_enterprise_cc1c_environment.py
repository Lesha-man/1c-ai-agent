from __future__ import annotations

from pathlib import Path

from integrations.enterprise._cc1c_lifecycle import child_environment


def test_child_environment_excludes_unrelated_secrets(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-cross-enterprise-boundary")
    monkeypatch.setenv("PATH", "C:\\Windows\\System32")
    browser_root = tmp_path / "playwright-browsers"

    environment = child_environment(browser_root)

    assert "OPENAI_API_KEY" not in environment
    assert environment["PLAYWRIGHT_BROWSERS_PATH"] == str(browser_root)
    assert environment["WEB_TEST_PRESERVE_CLIPBOARD"] == "0"
    assert environment["PATH"] == "C:\\Windows\\System32"
