from __future__ import annotations

import json
import locale
import shlex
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


def _command_file_arguments(path: Path) -> tuple[str, ...]:
    raw = path.read_bytes().decode(locale.getpreferredencoding(False) or "utf-8")
    tokens = shlex.split(raw, posix=False)
    return tuple(
        token[1:-1] if len(token) >= 2 and token.startswith('"') and token.endswith('"') else token
        for token in tokens
    )


class _DriftingCaptureRunner:
    def __init__(self, *, agent_extensions: tuple[str, ...] = ()) -> None:
        self.base_dumps = 0
        self.agent_extensions = agent_extensions
        self.agent_queries = 0
        self.requests: list[ProcessRequest] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        if request.executable.name.casefold() == "powershell.exe":
            self.agent_queries += 1
            return ProcessOutcome(
                True,
                0,
                0.01,
                stdout=json.dumps(
                    {
                        "schema_version": 1,
                        "extensions": [
                            {
                                "name": name,
                                "active": True,
                                "safe_mode_kind": "boolean",
                                "safe_mode": True,
                                "safe_mode_profile": None,
                                "unsafe_action_protection": True,
                                "scope": "infobase",
                            }
                            for name in self.agent_extensions
                        ],
                    }
                ),
            )
        assert request.arguments[0] == "/@"
        arguments = _command_file_arguments(Path(request.arguments[1]))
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


def _selected(tmp_path: Path) -> SelectedInfobase:
    selected_root = tmp_path / "selected"
    selected_root.mkdir()
    (selected_root / "1Cv8.1CD").write_bytes(b"customer-data-must-not-change")
    return SelectedInfobase(
        "Developer TEST",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=selected_root,
    )


def _settings(tmp_path: Path) -> InfobaseIntakeSettings:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    return InfobaseIntakeSettings(
        executable,
        tmp_path / "capture",
        tmp_path / "evidence",
    )


@pytest.mark.asyncio
async def test_product_capture_rejects_destination_drift_between_read_only_passes(
    tmp_path: Path,
) -> None:
    selected = _selected(tmp_path)
    assert selected.file_path is not None
    settings = _settings(tmp_path)
    runner = _DriftingCaptureRunner()
    intake = create_product_infobase_intake(settings, runner=runner)

    with pytest.raises(InfobaseIntakeError, match="changed during capture stability"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    dump_requests = [
        request
        for request in runner.requests
        if request.executable.name.casefold() != "powershell.exe"
    ]
    assert runner.base_dumps == 2
    assert len(dump_requests) == 4
    assert runner.agent_queries == 1
    assert not settings.capture_root.exists()
    assert not any(tmp_path.glob(".capture.stability-*"))
    assert (selected.file_path / "1Cv8.1CD").read_bytes() == b"customer-data-must-not-change"


@pytest.mark.asyncio
async def test_product_capture_rejects_extension_missing_from_all_extensions_dump(
    tmp_path: Path,
) -> None:
    selected = _selected(tmp_path)
    assert selected.file_path is not None
    settings = _settings(tmp_path)
    runner = _DriftingCaptureRunner(agent_extensions=("Existing",))
    intake = create_product_infobase_intake(settings, runner=runner)

    with pytest.raises(InfobaseIntakeError, match="differs from dumped extension set"):
        await intake.prepare(
            selected,
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
        )

    dump_requests = [
        request
        for request in runner.requests
        if request.executable.name.casefold() != "powershell.exe"
    ]
    assert len(dump_requests) == 2
    assert runner.agent_queries == 1
    assert not settings.capture_root.exists()
    assert not any(tmp_path.glob(".capture.stability-*"))
    assert (selected.file_path / "1Cv8.1CD").read_bytes() == b"customer-data-must-not-change"
