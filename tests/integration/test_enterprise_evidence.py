from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

from integrations.enterprise import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind
from integrations.enterprise._cc1c_evidence import (
    _write_unique,
    capture_failure_screenshot,
)
from integrations.enterprise._cc1c_source import Cc1cWebTestSettings
from tools.onec import EvidenceKind
from tools.onec import TestScenarioId as ScenarioId


def test_enterprise_evidence_keeps_retries_and_sanitized_collisions(tmp_path: Path) -> None:
    first, _, first_digest = _write_unique(
        tmp_path,
        "run",
        "fixture/a",
        ".json",
        b"first",
    )
    retry, _, retry_digest = _write_unique(
        tmp_path,
        "run",
        "fixture/a",
        ".json",
        b"retry",
    )
    sanitized_collision, _, collision_digest = _write_unique(
        tmp_path,
        "run",
        "fixture-a",
        ".json",
        b"other",
    )

    assert first != retry != sanitized_collision
    assert first.read_bytes() == b"first"
    assert retry.read_bytes() == b"retry"
    assert sanitized_collision.read_bytes() == b"other"
    assert first_digest == retry_digest
    assert collision_digest != first_digest


def test_failure_screenshot_is_copied_to_durable_evidence(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    evidence_root = tmp_path / "evidence"
    source = runtime / "web-test" / "error-shot.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x89PNG\r\nfixture")
    settings = cast(
        Cc1cWebTestSettings,
        SimpleNamespace(
            runtime_root=runtime,
            evidence_root=evidence_root,
            run_id="run",
        ),
    )
    scenario = AcceptanceScenario(
        scenario_id=ScenarioId("fixture.screenshot"),
        name="Screenshot",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )

    ref = capture_failure_screenshot(settings, scenario)

    assert ref is not None and ref.kind is EvidenceKind.SCREENSHOT
    assert Path(ref.location).read_bytes() == source.read_bytes()
    assert Path(ref.location).parent == evidence_root
    assert ref.sha256 is not None
