from __future__ import annotations

from pathlib import Path

import pytest

from integrations.infobase_extension_state import create_product_infobase_intake
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeError,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import OperationControls


class _DriftingCaptureRunner:
    def __init__(self) -> None:
        self.base_dumps = 0
        self.requests: list[ProcessRequest] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        arguments = request.arguments
        result = Path(arguments[arguments.index("/DumpResult") + 1])
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text("0", encoding="utf-8")
        destination = Path(arguments[arguments.index("/DumpConfigToFiles") + 1])
        if "-AllExtensions" not in arguments:
            self.base_dumps += 1
            (destination / "Configuration.xml").write_text(
                f"<MetaDataObject generation='{self.base_dumps}'/>",
                encoding="utf-8",
            )
        return ProcessOutcome(True, 0, 0.01)


@pytest.mark.asyncio
async def test_product_capture_rejects_destination_drift_between_read_only_passes(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    selected_root = tmp_path / "selected"
    selected_root.mkdir()
    (selected_root / "1Cv8.1CD").write_bytes(b"customer-data-must-not-change")
    selected = SelectedInfobase(
        "Developer TEST",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=selected_root,
    )
    settings = InfobaseIntakeSettings(
        executable,
        tmp_path / "capture",
        tmp_path / "evidence",
    )
    runner = _DriftingCaptureRunner()
    intake = create_product_infobase_intake(settings, runner=runner)

    with pytest.raises(InfobaseIntakeError, match="changed during capture stability"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    assert runner.base_dumps == 2
    assert len(runner.requests) == 4
    assert not settings.capture_root.exists()
    assert not any(tmp_path.glob(".capture.stability-*"))
    assert (selected_root / "1Cv8.1CD").read_bytes() == b"customer-data-must-not-change"
