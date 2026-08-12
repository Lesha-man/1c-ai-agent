from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from tools.onec import EvidenceKind, OperationControls, OperationStatus

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("official 1C CLI integration requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _read_native_result(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").strip()
    return data.decode("utf-8-sig").strip()


def _run_setup_phase(
    executable: Path,
    arguments: list[str],
    diagnostics: Path,
    phase: str,
) -> None:
    log_path = diagnostics / f"{phase}.log"
    result_path = diagnostics / f"{phase}.result"
    completed = subprocess.run(
        [
            str(executable),
            *arguments,
            "/Out",
            str(log_path),
            "/DumpResult",
            str(result_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    native = _read_native_result(result_path) if result_path.is_file() else "<missing>"
    if completed.returncode != 0 or native != "0":
        log_tail = ""
        if log_path.is_file():
            log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
        pytest.fail(
            f"{phase} failed: process={completed.returncode}; native={native}\n"
            f"stdout:\n{completed.stdout[-4000:]}\n"
            f"stderr:\n{completed.stderr[-4000:]}\n"
            f"/Out tail:\n{log_tail}"
        )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_official_cli_adapter_checks_and_updates_fresh_fixture(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    run_root = tmp_path / "onec-cli-run"
    seed_infobase = run_root / "seed"
    infobase = run_root / "База с пробелом"
    run_root.mkdir()

    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "onec-cli-integration-results"
    )
    diagnostics = diagnostics_parent / f"adapter-{uuid4().hex}"
    diagnostics.mkdir(parents=True)

    try:
        # CREATEINFOBASE has its own connection-string parser whose quoting rules differ from
        # ordinary argv paths. Bootstrap with a simple run-specific path, then rename after the
        # process exits so the product adapter is still exercised against spaces + Cyrillic.
        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed_infobase};"],
            diagnostics,
            "00-create-infobase",
        )
        assert (seed_infobase / "1Cv8.1CD").is_file()
        seed_infobase.rename(infobase)
        assert (infobase / "1Cv8.1CD").is_file()

        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(FIXTURE),
                "-Format",
                "Hierarchical",
                "/DisableStartupDialogs",
            ],
            diagnostics,
            "10-load-fixture",
        )

        adapter = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=infobase,
                evidence_root=diagnostics / "adapter-evidence",
                executable=executable,
                disposable_test_infobase=True,
                result_settle_seconds=2.0,
            )
        )
        controls = OperationControls(timeout_seconds=120)

        update = await adapter.update_database(controls)
        assert update.status is OperationStatus.SUCCEEDED
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in update.evidence)

        check = await adapter.check_configuration(controls)
        assert check.status is OperationStatus.SUCCEEDED
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in check.evidence)

        for result in (update, check):
            native_refs = [
                item for item in result.evidence if item.kind is EvidenceKind.NATIVE_RESULT
            ]
            assert native_refs
            native_path = Path(native_refs[0].location)
            assert native_path.is_file()
            assert _read_native_result(native_path) == "0"
    finally:
        shutil.rmtree(run_root, ignore_errors=False)
