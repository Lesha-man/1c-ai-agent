from __future__ import annotations

from pathlib import Path

from integrations.enterprise._cc1c_browser_mode import (
    select_run_owned_full_chromium_headless,
)


def _session_path(tmp_path: Path) -> Path:
    session = tmp_path / "web-test" / "engine" / "core" / "session.mjs"
    session.parent.mkdir(parents=True)
    return session


def test_select_run_owned_full_chromium_headless_is_idempotent(tmp_path: Path) -> None:
    session = _session_path(tmp_path)
    old_launch = (
        "setBrowser(await chromium.launch({ "
        "headless: process.env.WEB_TEST_HEADLESS === '1', "
        "args: ['--start-maximized', '--disable-gpu'] }));"
    )
    session.write_text(f"before\n{old_launch}\nafter\n", encoding="utf-8")

    assert select_run_owned_full_chromium_headless(tmp_path)
    assert select_run_owned_full_chromium_headless(tmp_path)

    updated = session.read_text(encoding="utf-8")
    assert old_launch not in updated
    assert updated.count("channel: 'chromium'") == 1
    assert "headless: process.env.WEB_TEST_HEADLESS === '1'" in updated
    assert "args: ['--start-maximized', '--disable-gpu']" in updated


def test_select_run_owned_full_chromium_headless_fails_closed_on_unknown_layout(
    tmp_path: Path,
) -> None:
    session = _session_path(tmp_path)
    original = "export const changedUpstreamShape = true;\n"
    session.write_text(original, encoding="utf-8")

    assert not select_run_owned_full_chromium_headless(tmp_path)
    assert session.read_text(encoding="utf-8") == original
