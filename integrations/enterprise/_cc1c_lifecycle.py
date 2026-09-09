from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
from pathlib import Path
from time import perf_counter

from tools.onec import OperationControls

from ._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner
from ._cc1c_source import Cc1cWebTestSettings

_CHILD_ENV_ALLOWLIST = frozenset(
    {
        "APPDATA",
        "COMSPEC",
        "HOME",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "WINDIR",
    }
)
_APACHE_THREAD_STACK_BLOCK = """

# 1C file infobase: keep the Windows Apache worker stack explicit.
<IfModule mpm_winnt_module>
    ThreadStackSize 8388608
</IfModule>
"""


def child_environment(browser_root: Path) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if key.upper() in _CHILD_ENV_ALLOWLIST
    }
    environment["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_root)
    environment["WEB_TEST_DISABLE_HOST_EXTENSIONS"] = "1"
    environment["WEB_TEST_HEADLESS"] = "1"
    environment["WEB_TEST_PRESERVE_CLIPBOARD"] = "0"
    return environment


def remaining_controls(controls: OperationControls, deadline: float) -> OperationControls:
    remaining = max(0.001, deadline - perf_counter())
    return OperationControls(
        timeout_seconds=remaining,
        deadline=controls.deadline,
        cancellation=controls.cancellation,
    )


def harden_run_owned_web_runtime(runtime_root: Path) -> bool:
    """Constrain the pinned web runtime to loopback and non-interactive CI browser use."""
    web_publish = runtime_root / "web-publish" / "web-publish.ps1"
    session = runtime_root / "web-test" / "engine" / "core" / "session.mjs"
    try:
        publish_text = web_publish.read_text(encoding="utf-8-sig")
        session_text = session.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False

    publish_text, ok = _replace_count_or_accept(
        publish_text,
        "Listen $Port",
        "Listen 127.0.0.1:$Port",
        expected=1,
    )
    if not ok:
        return False
    publish_text, ok = _replace_count_or_accept(
        publish_text,
        "Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1",
        (
            "Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | "
            "Where-Object { $_.State -eq 'Listen' } | Select-Object -First 1"
        ),
        expected=1,
    )
    if not ok:
        return False
    expected_headless = 4 if "const launchArgs = ['--start-maximized'];" in session_text else 2
    session_text, ok = _replace_count_or_accept(
        session_text,
        "headless: false",
        "headless: process.env.WEB_TEST_HEADLESS === '1'",
        expected=expected_headless,
    )
    if not ok:
        return False
    session_text, ok = _replace_count_or_accept(
        session_text,
        "function findExtension(overridePath) {\n  if (overridePath) {",
        (
            "function findExtension(overridePath) {\n"
            "  if (process.env.WEB_TEST_DISABLE_HOST_EXTENSIONS === '1') return null;\n"
            "  if (overridePath) {"
        ),
        expected=1,
    )
    if not ok:
        return False
    session_text, ok = _replace_count_or_accept(
        session_text,
        "          '--start-maximized',\n          '--disable-extensions-except=' + extPath,",
        (
            "          '--start-maximized',\n"
            "          '--disable-gpu',\n"
            "          '--disable-extensions-except=' + extPath,"
        ),
        expected=1,
    )
    if not ok:
        return False
    session_text, ok = _replace_count_or_accept(
        session_text,
        "args: ['--start-maximized']",
        "args: ['--start-maximized', '--disable-gpu']",
        expected=1,
    )
    if not ok:
        return False
    session_text, ok = _replace_count_or_accept(
        session_text,
        "    try { browser.browser?.()?.process?.()?.kill('SIGKILL'); } catch {}",
        "    // Runner isolation: no SIGKILL fallback for persistent-context Chromium.",
        expected=1,
    )
    if not ok:
        return False
    session_text, ok = _replace_count_or_accept(
        session_text,
        "    try { browser.process?.()?.kill('SIGKILL'); } catch {}",
        "    // Runner isolation: no SIGKILL fallback for Chromium.",
        expected=1,
    )
    if not ok:
        return False

    try:
        web_publish.write_text(publish_text, encoding="utf-8-sig")
        session.write_text(session_text, encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return True


def restore_run_owned_web_runtime(runtime_root: Path, cc_skills_root: Path) -> bool:
    """Restore the two pinned scripts modified by runtime hardening."""
    source_publish = (
        cc_skills_root / ".claude" / "skills" / "web-publish" / "scripts" / "web-publish.ps1"
    )
    source_session = (
        cc_skills_root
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
    try:
        publish_bytes = source_publish.read_bytes()
        session_bytes = source_session.read_bytes()
        runtime_publish.write_bytes(publish_bytes)
        runtime_session.write_bytes(session_bytes)
    except OSError:
        return False
    return True


def _replace_count_or_accept(
    text: str,
    old: str,
    new: str,
    *,
    expected: int,
) -> tuple[str, bool]:
    old_count = text.count(old)
    new_count = text.count(new)
    if old_count == expected and new_count == 0:
        return text.replace(old, new), True
    if old_count == 0 and new_count == expected:
        return text, True
    return text, False


async def publish(
    settings: Cc1cWebTestSettings,
    runner: WindowsOwnedTreeRunner,
    environment: dict[str, str],
    controls: OperationControls,
) -> TreeProcessOutcome:
    seed = settings.runtime_root / "apache-seed"
    try:
        shutil.copytree(seed, settings.apache_root, symlinks=False)
    except OSError as exc:
        return TreeProcessOutcome(
            started=False,
            exit_code=None,
            stderr=f"could not create run-owned Apache copy: {exc}",
        )
    if not _configure_apache_server_root(settings.apache_root):
        return TreeProcessOutcome(
            started=False,
            exit_code=None,
            stderr="could not configure run-owned Apache ServerRoot",
        )
    powershell = Path(shutil.which("powershell.exe") or "powershell.exe")
    web_publish = settings.runtime_root / "web-publish" / "web-publish.ps1"
    diagnostic_root = settings.evidence_root.parent
    outcome = await runner.run(
        powershell,
        (
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(web_publish),
            "-V8Path",
            str(settings.onec_bin),
            "-InfoBasePath",
            str(settings.infobase_path),
            "-AppName",
            settings.publication_name,
            "-ApachePath",
            str(settings.apache_root),
            "-Port",
            str(settings.port),
        ),
        controls,
        cwd=settings.run_root,
        env=environment,
    )
    try:
        diagnostic_root.mkdir(parents=True, exist_ok=True)
        (diagnostic_root / "enterprise-publication.txt").write_text(
            (
                f"started={outcome.started}\n"
                f"exit_code={outcome.exit_code}\n"
                f"timed_out={outcome.timed_out}\n"
                f"cancelled={outcome.cancelled}\n"
                f"termination_confirmed={outcome.termination_confirmed}\n"
                f"stdout:\n{outcome.stdout}\n"
                f"stderr:\n{outcome.stderr}\n"
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    return outcome


def _configure_apache_server_root(apache_root: Path) -> bool:
    config = apache_root / "conf" / "httpd.conf"
    try:
        text = config.read_text(encoding="utf-8-sig")
        replacement = f'Define SRVROOT "{apache_root.as_posix()}"'
        updated, count = re.subn(
            r"(?m)^\s*Define\s+SRVROOT\s+.*$",
            lambda _: replacement,
            text,
            count=1,
        )
        if count != 1:
            return False
        if "ThreadStackSize 8388608" not in updated:
            updated = updated.rstrip() + _APACHE_THREAD_STACK_BLOCK
        config.write_text(updated, encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return True


async def stop_apache(
    settings: Cc1cWebTestSettings,
    runner: WindowsOwnedTreeRunner,
    environment: dict[str, str],
) -> bool:
    httpd = settings.apache_root / "bin" / "httpd.exe"
    powershell = shutil.which("powershell.exe")
    if not httpd.exists():
        return True
    if powershell is None:
        return False
    cleanup_env = dict(environment)
    cleanup_env["ONEC_AI_OWNED_HTTPD"] = str(httpd)
    script = (
        "$target=[System.IO.Path]::GetFullPath($env:ONEC_AI_OWNED_HTTPD); "
        "$p=@(Get-Process httpd -ErrorAction SilentlyContinue | Where-Object { "
        "try { [System.IO.Path]::GetFullPath($_.Path) -ieq $target } catch { $false } "
        "}); $p | Stop-Process -Force -ErrorAction SilentlyContinue; "
        "Start-Sleep -Milliseconds 200; "
        "$left=@(Get-Process httpd -ErrorAction SilentlyContinue | Where-Object { "
        "try { [System.IO.Path]::GetFullPath($_.Path) -ieq $target } catch { $false } "
        ' }); $left | ForEach-Object { Write-Output ("remaining_httpd pid={0} path={1}" -f $_.Id,$_.Path) }; '
        "if($left.Count -gt 0){exit 2}else{exit 0}"
    )
    stop_deadline = perf_counter() + 10.0
    while True:
        outcome = await runner.run(
            Path(powershell),
            ("-NoProfile", "-Command", script),
            OperationControls(timeout_seconds=5.0),
            env=cleanup_env,
        )
        if _cleanup_succeeded(outcome):
            break
        if outcome.exit_code != 2:
            print(
                f"[enterprise-cleanup] apache-stop-failed exit={outcome.exit_code} "
                f"stdout={outcome.stdout!r} stderr={outcome.stderr!r}",
                flush=True,
            )
            return False
        if perf_counter() >= stop_deadline:
            print(
                f"[enterprise-cleanup] apache-stop-timeout exit={outcome.exit_code} "
                f"stdout={outcome.stdout!r} stderr={outcome.stderr!r}",
                flush=True,
            )
            return False
        await asyncio.sleep(0.25)

    unlink_deadline = perf_counter() + 10.0
    while True:
        try:
            current_mode = httpd.stat().st_mode
            httpd.chmod(current_mode | stat.S_IWRITE)
            httpd.unlink()
        except FileNotFoundError:
            return True
        except PermissionError as exc:
            if perf_counter() >= unlink_deadline:
                print(
                    f"[enterprise-cleanup] apache-unlink-timeout path={httpd} error={exc}",
                    flush=True,
                )
                return False
            await asyncio.sleep(0.25)
        except OSError as exc:
            print(
                f"[enterprise-cleanup] apache-unlink-error path={httpd} error={exc}",
                flush=True,
            )
            return False
        else:
            return True


async def wait_for_browser_exit(
    browser_root: Path,
    runner: WindowsOwnedTreeRunner,
    environment: dict[str, str],
) -> bool:
    powershell = shutil.which("powershell.exe")
    if powershell is None or not browser_root.exists():
        return powershell is not None or not browser_root.exists()
    cleanup_env = dict(environment)
    cleanup_env["ONEC_AI_BROWSER_ROOT"] = str(browser_root)
    script = (
        "$root=[System.IO.Path]::GetFullPath($env:ONEC_AI_BROWSER_ROOT).TrimEnd('\\')+'\\'; "
        "$p=@(Get-Process -ErrorAction SilentlyContinue | Where-Object { "
        "try { $path=[System.IO.Path]::GetFullPath($_.Path); "
        "$path.StartsWith($root,[System.StringComparison]::OrdinalIgnoreCase) } "
        "catch { $false } }); "
        "if($p.Count -gt 0){exit 2}else{exit 0}"
    )
    deadline = perf_counter() + 10.0
    while True:
        outcome = await runner.run(
            Path(powershell),
            ("-NoProfile", "-Command", script),
            OperationControls(timeout_seconds=5.0),
            env=cleanup_env,
        )
        if _cleanup_succeeded(outcome):
            return True
        if outcome.exit_code != 2:
            print(
                f"[enterprise-cleanup] browser-probe-failed exit={outcome.exit_code} "
                f"stdout={outcome.stdout!r} stderr={outcome.stderr!r}",
                flush=True,
            )
            return False
        if perf_counter() >= deadline:
            snapshot_script = (
                "$root=[System.IO.Path]::GetFullPath($env:ONEC_AI_BROWSER_ROOT).TrimEnd('\\')+'\\'; "
                "$p=@(Get-Process -ErrorAction SilentlyContinue | Where-Object { "
                "try { $path=[System.IO.Path]::GetFullPath($_.Path); "
                "$path.StartsWith($root,[System.StringComparison]::OrdinalIgnoreCase) } "
                "catch { $false } }); "
                "$p | ForEach-Object { Write-Output "
                '("remaining_browser pid={0} name={1} path={2}" -f '
                "$_.Id,$_.ProcessName,$_.Path) }"
            )
            snapshot = await runner.run(
                Path(powershell),
                ("-NoProfile", "-Command", snapshot_script),
                OperationControls(timeout_seconds=5.0),
                env=cleanup_env,
            )
            print(
                f"[enterprise-cleanup] browser-timeout stdout={snapshot.stdout!r} "
                f"stderr={snapshot.stderr!r}",
                flush=True,
            )
            return False
        await asyncio.sleep(0.25)


def remove_generated_web_test_artifacts(web_test_dir: Path) -> bool:
    artifact = web_test_dir / "error-shot.png"
    try:
        if artifact.exists() or artifact.is_symlink():
            artifact.unlink()
    except OSError:
        return False
    return not artifact.exists() and not artifact.is_symlink()


def _cleanup_succeeded(outcome: TreeProcessOutcome) -> bool:
    return (
        outcome.started
        and not outcome.timed_out
        and not outcome.cancelled
        and outcome.exit_code == 0
        and outcome.termination_confirmed
    )
