from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, cast

from agent.discovery import DiscoveryRequest
from agent.discovery import engine as discovery_engine
from integrations import local_runtime_base

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_realistic_luna_canary.py"
POST_EDIT_PROBE = ROOT / "scripts" / "run_realistic_post_edit_probe.py"
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"


def _load_module(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_script() -> Any:
    return _load_module(SCRIPT, "realistic_luna_canary_script")


def test_luna_canary_selects_localized_task_from_terra_pack_and_forces_code_search() -> None:
    script = _load_script()
    terra_localized = {
        "task_id": "rt-01-localized",
        "family": "localized-bug",
        "request": "terra request",
        "target_path": "CommonModules/Small/Ext/Module.bsl",
        "allowed_paths": ["CommonModules/Small/Ext/Module.bsl"],
        "mutation": {
            "before": 'Сообщить("Простой текст");',
            "after": 'Сообщить("Простой текст [BenchmarkBroken]");',
        },
        "budget": {"max_attempts": 3, "max_seconds": 840.0},
    }
    terra_metadata = {
        "task_id": "rt-05-metadata",
        "family": "metadata",
        "request": "metadata request",
        "target_path": "Catalogs/Test.xml",
        "allowed_paths": ["Catalogs/Test.xml"],
        "mutation": {"before": "A", "after": "B"},
        "budget": {"max_attempts": 3, "max_seconds": 840.0},
    }

    task = cast(
        dict[str, Any],
        script._select_luna_task((terra_metadata, terra_localized)),
    )
    request_text = cast(str, task["request"])
    request = DiscoveryRequest(request_text, local_runtime_base._search_terms(request_text))
    selected_terms = discovery_engine._selected_search_terms(request)

    assert task["family"] == "localized-bug"
    assert task["task_id"] == "realistic-luna-localized-canary"
    assert task["target_path"] == terra_localized["target_path"]
    assert task["allowed_paths"] == terra_localized["allowed_paths"]
    assert task["budget"] == {"max_attempts": 1, "max_seconds": 840.0}
    assert "[BenchmarkLunaBroken]" in cast(dict[str, str], task["mutation"])["after"]
    assert "[BenchmarkBroken]" in cast(dict[str, str], terra_localized["mutation"])["after"]
    assert selected_terms
    assert selected_terms[0] == "BenchmarkLunaBroken"
    assert not discovery_engine._supports_exact_metadata_attribute_anchor(request)


def test_post_edit_probe_applies_only_exact_marker_removal() -> None:
    probe = _load_module(POST_EDIT_PROBE, "realistic_post_edit_probe_script")
    source = '\ufeffСообщить("Текст[BenchmarkLunaBroken]");\r\n'

    repaired = probe._exact_marker_repair(source)

    assert repaired == '\ufeffСообщить("Текст");\r\n'


def test_post_edit_probe_is_unpaid_and_gates_broker_checkout() -> None:
    probe = POST_EDIT_PROBE.read_text(encoding="utf-8")
    workflow = WORKFLOW.read_text(encoding="utf-8")
    step = "Run deterministic post-edit Enterprise probe before paid broker"

    assert "session.run(" not in probe
    assert "model_invocations=0" in probe
    assert "post-edit UpdateDBCfg" in probe
    assert "post-update Enterprise" in probe
    assert step in workflow
    assert workflow.index("Prepare Luna task before paid broker") < workflow.index(step)
    assert workflow.index(step) < workflow.index("Checkout trusted broker policy")
    assert "run_realistic_post_edit_probe.py" in workflow
