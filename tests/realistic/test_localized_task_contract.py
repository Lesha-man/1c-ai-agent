from __future__ import annotations

from typing import Any, cast

from scripts.run_realistic_luna_canary import CANARY_MARKER, _select_luna_task
from tests.realistic.private_tasks import _localized_bug_candidate


def test_localized_task_marker_is_exactly_the_seeded_suffix() -> None:
    task = _localized_bug_candidate(
        "CommonModules/Test/Ext/Module.bsl",
        'Сообщить("Привет");\n',
    )

    assert task is not None
    mutation = cast(dict[str, str], task["mutation"])
    assert mutation["before"] == '"Привет"'
    assert mutation["after"] == '"Привет[BenchmarkBroken]"'
    assert "суффикс `[BenchmarkBroken]`" in cast(str, task["request"])


def test_luna_marker_reuses_the_exact_localized_suffix_contract() -> None:
    terra = _localized_bug_candidate(
        "CommonModules/Test/Ext/Module.bsl",
        'Сообщить("Привет");\n',
    )
    assert terra is not None

    task = _select_luna_task((cast(dict[str, Any], terra),))
    mutation = cast(dict[str, str], task["mutation"])

    assert mutation["after"] == f'"Привет[{CANARY_MARKER}]"'
    assert f"суффикс `[{CANARY_MARKER}]`" in cast(str, task["request"])
