from __future__ import annotations

from pathlib import Path

from integrations.enterprise._cc1c_lifecycle import (
    harden_run_owned_web_runtime,
    restore_run_owned_web_runtime,
)
from integrations.enterprise._cc1c_paths import runtime_matches_pinned_source
from integrations.enterprise._cc1c_runtime_restore import restore_pinned_runtime_state


def _fixture_runtime(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    pinned = tmp_path / "pinned"
    runtime = tmp_path / "runtime"
    source_publish = pinned / ".claude/skills/web-publish/scripts/web-publish.ps1"
    source_session = pinned / ".claude/skills/web-test/scripts/engine/core/session.mjs"
    runtime_publish = runtime / "web-publish/web-publish.ps1"
    runtime_session = runtime / "web-test/engine/core/session.mjs"

    publish_text = (
        '$globalBlock = @"\nListen $Port\n"@\n'
        "$portCheck = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | "
        "Select-Object -First 1\n"
    )
    session_text = (
        "function findExtension(overridePath) {\n"
        "  if (overridePath) {\n"
        "    return overridePath;\n"
        "  }\n"
        "}\n"
        "const first = { headless: false, args: [\n"
        "          '--start-maximized',\n"
        "          '--disable-extensions-except=' + extPath,\n"
        "] };\n"
        "const second = { headless: false, args: ['--start-maximized'] };\n"
        "    try { browser.browser?.()?.process?.()?.kill('SIGKILL'); } catch {}\n"
        "    try { browser.process?.()?.kill('SIGKILL'); } catch {}\n"
    )

    for path in (source_publish, source_session, runtime_publish, runtime_session):
        path.parent.mkdir(parents=True, exist_ok=True)
    source_publish.write_text(publish_text, encoding="utf-8-sig")
    source_session.write_text(session_text, encoding="utf-8")
    runtime_publish.write_bytes(source_publish.read_bytes())
    runtime_session.write_bytes(source_session.read_bytes())
    return pinned, runtime, runtime_publish, runtime_session


def test_hardened_runtime_restores_exact_pinned_source(tmp_path: Path) -> None:
    pinned, runtime, _runtime_publish, _runtime_session = _fixture_runtime(tmp_path)

    assert runtime_matches_pinned_source(pinned, runtime)
    assert harden_run_owned_web_runtime(runtime)
    assert not runtime_matches_pinned_source(pinned, runtime)
    assert restore_run_owned_web_runtime(runtime, pinned)
    assert runtime_matches_pinned_source(pinned, runtime)


def test_reusable_runtime_removes_generated_files_and_restores_all_pinned_scripts(
    tmp_path: Path,
) -> None:
    pinned, runtime, _runtime_publish, runtime_session = _fixture_runtime(tmp_path)
    source_run = pinned / ".claude/skills/web-test/scripts/run.mjs"
    runtime_run = runtime / "web-test/run.mjs"
    source_run.write_text("export const pinned = true;\n", encoding="utf-8")
    runtime_run.write_bytes(source_run.read_bytes())
    node_module = runtime / "web-test/node_modules/playwright/package.json"
    node_module.parent.mkdir(parents=True, exist_ok=True)
    node_module.write_text('{"name":"playwright"}\n', encoding="utf-8")

    runtime_session.write_text("mutated runtime\n", encoding="utf-8")
    runtime_run.write_text("mutated entrypoint\n", encoding="utf-8")
    generated = runtime / "web-test/error-shot-17.png"
    generated.write_bytes(b"generated")

    assert not runtime_matches_pinned_source(pinned, runtime)
    assert restore_pinned_runtime_state(runtime, pinned)
    assert runtime_matches_pinned_source(pinned, runtime)
    assert (
        runtime_session.read_bytes()
        == (pinned / ".claude/skills/web-test/scripts/engine/core/session.mjs").read_bytes()
    )
    assert runtime_run.read_bytes() == source_run.read_bytes()
    assert not generated.exists()
    assert node_module.read_text(encoding="utf-8") == '{"name":"playwright"}\n'
