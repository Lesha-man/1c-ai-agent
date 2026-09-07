from __future__ import annotations

from pathlib import Path

_HARDENED_HEADLESS_LAUNCH = (
    "setBrowser(await chromium.launch({ "
    "headless: process.env.WEB_TEST_HEADLESS === '1', "
    "args: ['--start-maximized', '--disable-gpu'] }));"
)
_FULL_CHROMIUM_HEADLESS_LAUNCH = (
    "setBrowser(await chromium.launch({ "
    "headless: process.env.WEB_TEST_HEADLESS === '1', "
    "channel: 'chromium', "
    "args: ['--start-maximized', '--disable-gpu'] }));"
)


def select_run_owned_full_chromium_headless(runtime_root: Path) -> bool:
    """Use Playwright's full Chromium build for the isolated CI headless launch."""

    session = runtime_root / "web-test" / "engine" / "core" / "session.mjs"
    try:
        text = session.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False

    old_count = text.count(_HARDENED_HEADLESS_LAUNCH)
    new_count = text.count(_FULL_CHROMIUM_HEADLESS_LAUNCH)
    if old_count == 1 and new_count == 0:
        updated = text.replace(
            _HARDENED_HEADLESS_LAUNCH,
            _FULL_CHROMIUM_HEADLESS_LAUNCH,
            1,
        )
    elif old_count == 0 and new_count == 1:
        updated = text
    else:
        return False

    try:
        session.write_text(updated, encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return True


__all__ = ["select_run_owned_full_chromium_headless"]
