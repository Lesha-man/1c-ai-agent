from __future__ import annotations

import platform
import subprocess
import sys
from pathlib import Path

RESULTS_DIR = Path("ci-results")


def run_process(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def write_result(name: str, output: str) -> None:
    (RESULTS_DIR / name).write_text(output, encoding="utf-8")


def run_check(name: str, command: list[str]) -> int:
    """Run one CI command, stream output, and persist a UTF-8 diagnostic file."""
    print(f"::group::{name}")
    completed = run_process(command)
    output = completed.stdout or ""
    print(output, end="" if output.endswith("\n") or not output else "\n")
    print("::endgroup::")
    write_result(f"{name}.txt", output)
    return completed.returncode


def capture(name: str, command: list[str]) -> subprocess.CompletedProcess[str]:
    completed = run_process(command)
    write_result(name, completed.stdout or "")
    return completed


def write_environment() -> None:
    commands = {
        "pip": [sys.executable, "-m", "pip", "--version"],
        "ruff": [sys.executable, "-m", "ruff", "--version"],
        "mypy": [sys.executable, "-m", "mypy", "--version"],
        "pytest": [sys.executable, "-m", "pytest", "--version"],
        "git": ["git", "--version"],
        "commit": ["git", "rev-parse", "HEAD"],
    }
    lines = [f"python={sys.version.replace(chr(10), ' ')}", f"platform={platform.platform()}"]
    for name, command in commands.items():
        completed = run_process(command)
        value = (completed.stdout or "").strip()
        lines.append(f"{name}={value or f'exit {completed.returncode}'}")
    write_result("environment.txt", "\n".join(lines) + "\n")


def generate_ruff_fix_artifacts() -> None:
    """Generate preview and combined safe-fix patches without changing the checkout."""
    capture(
        "ruff-lint-fixes.patch",
        [sys.executable, "-m", "ruff", "check", ".", "--fix", "--diff"],
    )
    capture("ruff-format.patch", [sys.executable, "-m", "ruff", "format", "--diff", "."])
    capture("git-status-before-autofix.txt", ["git", "status", "--short"])

    run_process([sys.executable, "-m", "ruff", "check", ".", "--fix"])
    run_process([sys.executable, "-m", "ruff", "format", "."])

    combined = capture("ruff-autofix.patch", ["git", "diff", "--binary", "--", "."])
    capture("ruff-autofix-stat.txt", ["git", "diff", "--stat", "--", "."])
    changed = run_process(["git", "diff", "--name-only", "--", "."])
    changed_files = [line for line in (changed.stdout or "").splitlines() if line]

    if changed_files:
        restore = run_process(["git", "restore", "--worktree", "--", *changed_files])
        if restore.returncode != 0:
            write_result("autofix-restore-error.txt", restore.stdout or "git restore failed\n")

    patch_has_changes = bool((combined.stdout or "").strip())
    instructions = [
        "# CI autofix patch",
        "",
        "CI generated this patch from safe Ruff lint fixes followed by Ruff formatting.",
        "The CI checkout was restored after the patch was captured.",
        "",
    ]
    if patch_has_changes:
        instructions.extend(
            [
                "Apply from the repository root:",
                "",
                "```text",
                "git apply --check ruff-autofix.patch",
                "git apply ruff-autofix.patch",
                "python -m ruff check .",
                "python -m ruff format --check .",
                "```",
            ]
        )
    else:
        instructions.append(
            "No safe combined patch was available. Inspect `ruff.txt` and `format.txt` manually."
        )
    write_result("AUTOFIX.md", "\n".join(instructions) + "\n")


def write_summary(outcomes: dict[str, str]) -> None:
    ordered = ("install", "ruff", "format", "mypy", "pytest")
    text = "".join(f"{name}={outcomes[name]}\n" for name in ordered)
    write_result("summary.txt", text)

    markdown = ["# Python CI results", "", "| Check | Result |", "|---|---|"]
    markdown.extend(f"| `{name}` | **{outcomes[name]}** |" for name in ordered)
    markdown.extend(
        [
            "",
            "Artifacts include raw output for every check and `environment.txt`.",
            "If Ruff lint/format fails, inspect `ruff-autofix.patch` and `AUTOFIX.md`.",
            "Pytest also writes `pytest-junit.xml` for structured test results.",
        ]
    )
    write_result("summary.md", "\n".join(markdown) + "\n")
    print(text, end="")


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    outcomes: dict[str, str] = {}
    install_code = run_check(
        "install",
        [sys.executable, "-m", "pip", "install", "-e", ".[dev]"],
    )
    outcomes["install"] = "success" if install_code == 0 else "failure"

    if install_code == 0:
        write_environment()
        checks = [
            ("ruff", [sys.executable, "-m", "ruff", "check", "."]),
            ("format", [sys.executable, "-m", "ruff", "format", "--check", "."]),
            ("mypy", [sys.executable, "-m", "mypy", "."]),
            (
                "pytest",
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-m",
                    "not integration",
                    "-q",
                    "--junitxml=ci-results/pytest-junit.xml",
                ],
            ),
        ]
        for name, command in checks:
            code = run_check(name, command)
            outcomes[name] = "success" if code == 0 else "failure"

        if outcomes["ruff"] != "success" or outcomes["format"] != "success":
            generate_ruff_fix_artifacts()
    else:
        outcomes.update(
            {"ruff": "skipped", "format": "skipped", "mypy": "skipped", "pytest": "skipped"}
        )

    write_summary(outcomes)
    return 0 if all(value == "success" for value in outcomes.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
