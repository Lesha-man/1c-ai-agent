from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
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


def test_luna_canary_uses_code_search_instead_of_metadata_anchor(tmp_path: Path) -> None:
    module_path = tmp_path / "CommonModules" / "Small" / "Ext" / "Module.bsl"
    module_path.parent.mkdir(parents=True)
    module_path.write_text(
        'Процедура Тест()\n    Сообщить("Простой текст");\nКонецПроцедуры\n',
        encoding="utf-8",
    )
    source = SimpleNamespace(
        modules=(
            SimpleNamespace(
                path=module_path,
                relative="CommonModules/Small/Ext/Module.bsl",
                size=module_path.stat().st_size,
            ),
        )
    )
    script = _load_script()

    task = cast(dict[str, Any], script._derive_easy_code_task(source))
    request_text = cast(str, task["request"])
    request = DiscoveryRequest(request_text, local_runtime_base._search_terms(request_text))

    assert task["family"] == "localized-bug"
    assert task["task_id"] == "realistic-luna-localized-canary"
    assert task["budget"] == {"max_attempts": 1, "max_seconds": 900.0}
    assert "[BenchmarkLunaBroken]" in cast(dict[str, str], task["mutation"])["after"]
    assert discovery_engine._selected_search_terms(request) == ("BenchmarkLunaBroken",)
    assert not discovery_engine._supports_exact_metadata_attribute_anchor(request)
