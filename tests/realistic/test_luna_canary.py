from __future__ import annotations

from scripts.run_realistic_luna_canary import (
    CANARY_MAX_MODEL_TURNS,
    CANARY_MODEL,
    CANARY_REASONING_EFFORT,
    CANARY_TASK_SECONDS,
    _simplify_task,
)


def test_luna_canary_is_deliberately_small_and_exactly_targeted() -> None:
    task = {
        "task_id": "rt-01-localized",
        "family": "localized-bug",
        "request": "original scored request",
        "target_path": "CommonModules/Test/Ext/Module.bsl",
        "allowed_paths": ["CommonModules/Test/Ext/Module.bsl"],
        "mutation": {
            "before": '"Исходный текст"',
            "after": '"Исходный текст [BenchmarkBroken]"',
        },
        "budget": {"max_attempts": 3, "max_seconds": 600.0},
    }

    canary = _simplify_task(task)

    assert CANARY_MODEL == "gpt-5.6-luna"
    assert CANARY_REASONING_EFFORT == "low"
    assert CANARY_MAX_MODEL_TURNS == 4
    assert CANARY_TASK_SECONDS == 240.0
    assert canary["task_id"] == "rt-canary-luna"
    assert canary["family"] == "luna-canary"
    assert canary["target_path"] == task["target_path"]
    assert canary["allowed_paths"] == [task["target_path"]]
    assert canary["mutation"] == task["mutation"]
    assert canary["budget"] == {"max_attempts": 1, "max_seconds": 240.0}
    assert task["target_path"] in str(canary["request"])
    assert "[BenchmarkBroken]" in str(canary["request"])
