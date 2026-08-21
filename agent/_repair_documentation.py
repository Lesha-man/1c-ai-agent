from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Protocol

from tools.model import ContextSegment
from tools.onec import DEFAULT_CONTROLS, OperationControls

from ._planner_types import Plan
from .state import TaskState
from .verifier import VerificationReport


@dataclass(frozen=True, slots=True)
class RepairDocumentationContext:
    segments: tuple[ContextSegment, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    blocked_reason: str | None = None
    external_dependency: bool = False

    def __post_init__(self) -> None:
        segment_ids = tuple(item.segment_id for item in self.segments)
        if len(segment_ids) != len(set(segment_ids)):
            raise ValueError("repair documentation context contains duplicate segments")
        if len(self.evidence_ids) != len(set(self.evidence_ids)):
            raise ValueError("repair documentation context contains duplicate evidence IDs")
        if not set(self.evidence_ids).issubset(segment_ids):
            raise ValueError("repair documentation evidence IDs must identify context segments")
        if self.blocked_reason is not None and not self.blocked_reason.strip():
            raise ValueError("repair documentation blocker must be non-empty")
        if self.external_dependency and self.blocked_reason is None:
            raise ValueError("external repair documentation dependency requires a blocker")


class RepairDocumentationPort(Protocol):
    async def prepare_repair(
        self,
        state: TaskState,
        plan: Plan,
        report: VerificationReport,
        controls: OperationControls,
        *,
        max_chars: int,
    ) -> RepairDocumentationContext: ...

    def record_material_use(self, evidence_ids: tuple[str, ...]) -> None: ...


_CURRENT_REPAIR_OPERATION_CONTROLS: ContextVar[OperationControls | None] = ContextVar(
    "current_repair_operation_controls",
    default=None,
)


def bind_repair_operation_controls(
    controls: OperationControls,
) -> Token[OperationControls | None]:
    return _CURRENT_REPAIR_OPERATION_CONTROLS.set(controls)


def reset_repair_operation_controls(token: Token[OperationControls | None]) -> None:
    _CURRENT_REPAIR_OPERATION_CONTROLS.reset(token)


def current_repair_operation_controls() -> OperationControls:
    return _CURRENT_REPAIR_OPERATION_CONTROLS.get() or DEFAULT_CONTROLS


__all__ = [
    "RepairDocumentationContext",
    "RepairDocumentationPort",
    "bind_repair_operation_controls",
    "current_repair_operation_controls",
    "reset_repair_operation_controls",
]
