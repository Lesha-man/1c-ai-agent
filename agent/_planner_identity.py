from __future__ import annotations

import hashlib


def expected_plan_id(task_id: str, revision: int) -> str:
    if revision < 1:
        raise ValueError("plan revision must be positive")
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return f"plan-{digest}-r{revision}"
