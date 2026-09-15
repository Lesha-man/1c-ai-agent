from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntake,
    InfobaseIntakeError,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import OperationControls


class _NeverRunner:
    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del request, controls
        raise AssertionError("platform process must not start for aliased run-owned state")


@pytest.mark.asyncio
@pytest.mark.parametrize("aliased_root", ["capture", "evidence"])
async def test_run_owned_alias_into_selected_file_infobase_fails_before_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    aliased_root: str,
) -> None:
    selected_root = tmp_path / "selected"
    selected_root.mkdir()
    (selected_root / "1Cv8.1CD").write_bytes(b"customer-data-must-not-change")
    selected = SelectedInfobase(
        "Developer TEST",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=selected_root,
    )
    assert selected.file_path is not None

    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    capture_alias = tmp_path / "capture-alias"
    evidence_alias = tmp_path / "evidence-alias"
    alias = capture_alias if aliased_root == "capture" else evidence_alias
    canonical_target = selected.file_path / f"{aliased_root}-state"

    original_realpath = os.path.realpath
    alias_absolute = os.path.abspath(alias)

    def _realpath(value: os.PathLike[str] | str) -> str:
        if os.path.abspath(value) == alias_absolute:
            return str(canonical_target)
        return original_realpath(value)

    monkeypatch.setattr(os.path, "realpath", _realpath)
    settings = InfobaseIntakeSettings(
        executable,
        capture_alias,
        evidence_alias,
    )
    resolved = settings.capture_root if aliased_root == "capture" else settings.evidence_root
    assert resolved == canonical_target

    intake = InfobaseIntake(settings, runner=_NeverRunner())
    with pytest.raises(InfobaseIntakeError, match="outside the selected"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    assert not canonical_target.exists()
