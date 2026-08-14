from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ._planner_types import Plan


def expected_plan_id(task_id: str, revision: int) -> str:
    if revision < 1:
        raise ValueError("plan revision must be positive")
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return f"plan-{digest}-r{revision}"


def canonical_plan_digest(plan: Plan) -> str:
    """Return a stable digest over the complete executable plan contract."""
    payload = json.dumps(
        asdict(plan),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
