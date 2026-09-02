from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, cast

from agent.discovery import DiscoveryRequest
from agent.discovery import engine as discovery_engine
from integrations import local_runtime_base

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_realistic_luna_canary.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("realistic_luna_canary_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        "budget": {"max_attempts": 3, "max_seconds": 600.0},
    }
    terra_metadata = {
        "task_id": "rt-05-metadata",
        "family": "metadata",
        "request": "metadata request",
        "target_path": "Catalogs/Test.xml",
        "allowed_paths": ["Catalogs/Test.xml"],
        "mutation": {"before": "A", "after": "B"},
        "budget": {"max_attempts": 3, "max_seconds": 600.0},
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
    assert task["budget"] == {"max_attempts": 1, "max_seconds": 600.0}
    assert "[BenchmarkLunaBroken]" in cast(dict[str, str], task["mutation"])["after"]
    assert "[BenchmarkBroken]" in cast(dict[str, str], terra_localized["mutation"])["after"]
    assert selected_terms
    assert selected_terms[0] == "BenchmarkLunaBroken"
    assert not discovery_engine._supports_exact_metadata_attribute_anchor(request)
