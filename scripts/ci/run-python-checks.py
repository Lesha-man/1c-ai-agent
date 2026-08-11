from __future__ import annotations

from pathlib import Path
import subprocess
import sys


RESULTS_DIR = Path("ci-results")


def run_check(name: str, command: list[str]) -> int:
    """Run one CI command, stream output, and persist a UTF-8 diagnostic file."""
    print(f"::group::{name}")
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = completed.stdout or ""
    print(output, end="" if output.endswith("\n") or not output else "\n")
    print("::endgroup::")
    (RESULTS_DIR / f"{name}.txt").write_text(output, encoding="utf-8")
    return completed.returncode


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    checks: list[tuple[str, list[str]]] = [
        ("install", [sys.executable, "-m", "pip", "install", "-e", ".[dev]"]),
    ]

    outcomes: dict[str, str] = {}
    install_name, install_command = checks[0]
    install_code = run_check(install_name, install_command)
    outcomes[install_name] = "success" if install_code == 0 else "failure"

    if install_code == 0:
        for name, command in [
            ("ruff", [sys.executable, "-m", "ruff", "check", "."]),
            ("mypy", [sys.executable, "-m", "mypy", "."]),
            ("pytest", [sys.executable, "-m", "pytest", "-m", "not integration", "-q"]),
        ]:
            code = run_check(name, command)
            outcomes[name] = "success" if code == 0 else "failure"
    else:
        outcomes.update({"ruff": "skipped", "mypy": "skipped", "pytest": "skipped"})

    summary = "".join(f"{name}={outcomes[name]}\n" for name in ("install", "ruff", "mypy", "pytest"))
    (RESULTS_DIR / "summary.txt").write_text(summary, encoding="utf-8")
    print(summary, end="")

    return 0 if all(value == "success" for value in outcomes.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
