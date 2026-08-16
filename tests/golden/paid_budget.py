from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass

from tools.model import ModelTurnResult

_BUDGET_DENIAL_MESSAGE = "Golden paid-model budget exhausted before provider dispatch"


class PaidBudgetConfigurationError(ValueError):
    """The externally supplied paid-model allowance is absent or invalid."""


@dataclass(frozen=True, slots=True)
class PaidModelBudget:
    max_model_turns: int
    max_input_tokens: int
    max_output_tokens: int
    input_token_allowance_per_call: int
    output_token_allowance_per_call: int

    def __post_init__(self) -> None:
        for name, value in (
            ("max_model_turns", self.max_model_turns),
            ("max_input_tokens", self.max_input_tokens),
            ("max_output_tokens", self.max_output_tokens),
            ("input_token_allowance_per_call", self.input_token_allowance_per_call),
            ("output_token_allowance_per_call", self.output_token_allowance_per_call),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise PaidBudgetConfigurationError(f"{name} must be a positive integer")
        if self.input_token_allowance_per_call > self.max_input_tokens:
            raise PaidBudgetConfigurationError(
                "input_token_allowance_per_call cannot exceed max_input_tokens"
            )
        if self.output_token_allowance_per_call > self.max_output_tokens:
            raise PaidBudgetConfigurationError(
                "output_token_allowance_per_call cannot exceed max_output_tokens"
            )

    def to_dict(self) -> dict[str, int]:
        return {
            "max_model_turns": self.max_model_turns,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "input_token_allowance_per_call": self.input_token_allowance_per_call,
            "output_token_allowance_per_call": self.output_token_allowance_per_call,
        }


@dataclass(frozen=True, slots=True)
class PaidBudgetReservation:
    reservation_id: int
    task_id: str
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class PaidBudgetContext:
    ledger: PaidBudgetLedger
    task_id: str


class PaidBudgetLedger:
    """Conservative pre-dispatch reservation ledger shared by one benchmark run."""

    __slots__ = (
        "_budget",
        "_next_reservation_id",
        "_open_reservations",
        "charged_input_tokens",
        "charged_output_tokens",
        "dispatched_calls",
        "exhausted",
        "input_usage_observed",
        "observed_input_tokens",
        "observed_output_tokens",
        "observed_total_tokens",
        "output_usage_observed",
        "prevented_calls",
        "provider_usage_exceeded_reservation",
        "stop_reason",
        "stop_task_id",
        "total_usage_observed",
    )

    def __init__(self, budget: PaidModelBudget) -> None:
        if not isinstance(budget, PaidModelBudget):
            raise TypeError("budget must be a PaidModelBudget")
        self._budget = budget
        self.dispatched_calls = 0
        self.prevented_calls = 0
        self.charged_input_tokens = 0
        self.charged_output_tokens = 0
        self.observed_input_tokens = 0
        self.observed_output_tokens = 0
        self.observed_total_tokens = 0
        self.input_usage_observed = False
        self.output_usage_observed = False
        self.total_usage_observed = False
        self.exhausted = False
        self.stop_reason: str | None = None
        self.stop_task_id: str | None = None
        self.provider_usage_exceeded_reservation = False
        self._next_reservation_id = 1
        self._open_reservations: dict[int, PaidBudgetReservation] = {}

    @property
    def budget(self) -> PaidModelBudget:
        return self._budget

    def reserve(self, task_id: str) -> PaidBudgetReservation | None:
        normalized_task = task_id.strip()
        if not normalized_task:
            raise ValueError("paid budget reservation requires a task_id")
        reason = self._pre_call_stop_reason()
        if reason is not None:
            self.prevented_calls += 1
            self.exhausted = True
            if self.stop_reason is None:
                self.stop_reason = reason
                self.stop_task_id = normalized_task
            return None

        reservation = PaidBudgetReservation(
            self._next_reservation_id,
            normalized_task,
            self.budget.input_token_allowance_per_call,
            self.budget.output_token_allowance_per_call,
        )
        self._next_reservation_id += 1
        self._open_reservations[reservation.reservation_id] = reservation
        self.dispatched_calls += 1
        self.charged_input_tokens += reservation.input_tokens
        self.charged_output_tokens += reservation.output_tokens
        return reservation

    def settle(self, reservation: PaidBudgetReservation, result: ModelTurnResult) -> None:
        self._finish_reservation(reservation)
        usage = result.usage
        if usage is None:
            return
        if usage.input_tokens is not None:
            self.input_usage_observed = True
            self.observed_input_tokens += usage.input_tokens
            self.charged_input_tokens += usage.input_tokens - reservation.input_tokens
            if usage.input_tokens > reservation.input_tokens:
                self.provider_usage_exceeded_reservation = True
        if usage.output_tokens is not None:
            self.output_usage_observed = True
            self.observed_output_tokens += usage.output_tokens
            self.charged_output_tokens += usage.output_tokens - reservation.output_tokens
            if usage.output_tokens > reservation.output_tokens:
                self.provider_usage_exceeded_reservation = True
        if usage.total_tokens is not None:
            self.total_usage_observed = True
            self.observed_total_tokens += usage.total_tokens
        self._detect_post_call_overrun(reservation.task_id)

    def settle_unknown(self, reservation: PaidBudgetReservation) -> None:
        """Keep the full conservative reservation charged when usage is unknown."""

        self._finish_reservation(reservation)

    def snapshot(self) -> dict[str, object]:
        return {
            "limits": self.budget.to_dict(),
            "dispatched_calls": self.dispatched_calls,
            "prevented_calls": self.prevented_calls,
            "charged": {
                "input_tokens": self.charged_input_tokens,
                "output_tokens": self.charged_output_tokens,
            },
            "observed": {
                "input_tokens": (self.observed_input_tokens if self.input_usage_observed else None),
                "output_tokens": (
                    self.observed_output_tokens if self.output_usage_observed else None
                ),
                "total_tokens": (self.observed_total_tokens if self.total_usage_observed else None),
            },
            "exhausted": self.exhausted,
            "stop_reason": self.stop_reason,
            "stop_task_id": self.stop_task_id,
            "provider_usage_exceeded_reservation": (self.provider_usage_exceeded_reservation),
            "open_reservations": len(self._open_reservations),
        }

    def _pre_call_stop_reason(self) -> str | None:
        if self.exhausted:
            return self.stop_reason or "paid-model-budget-exhausted"
        if self.dispatched_calls + 1 > self.budget.max_model_turns:
            return "max-model-turns"
        if (
            self.charged_input_tokens + self.budget.input_token_allowance_per_call
            > self.budget.max_input_tokens
        ):
            return "max-paid-input-tokens"
        if (
            self.charged_output_tokens + self.budget.output_token_allowance_per_call
            > self.budget.max_output_tokens
        ):
            return "max-paid-output-tokens"
        return None

    def _detect_post_call_overrun(self, task_id: str) -> None:
        reason: str | None = None
        if self.provider_usage_exceeded_reservation:
            reason = "provider-usage-exceeded-conservative-reservation"
        elif self.charged_input_tokens > self.budget.max_input_tokens:
            reason = "provider-input-usage-exceeded-budget"
        elif self.charged_output_tokens > self.budget.max_output_tokens:
            reason = "provider-output-usage-exceeded-budget"
        if reason is None:
            return
        self.exhausted = True
        if self.stop_reason is None:
            self.stop_reason = reason
            self.stop_task_id = task_id

    def _finish_reservation(self, reservation: PaidBudgetReservation) -> None:
        if not isinstance(reservation, PaidBudgetReservation):
            raise TypeError("reservation must be a PaidBudgetReservation")
        active = self._open_reservations.get(reservation.reservation_id)
        if active is None:
            raise RuntimeError("paid budget reservation is unknown or already settled")
        if active is not reservation:
            raise RuntimeError("paid budget reservation does not match the active reservation")
        del self._open_reservations[reservation.reservation_id]


_ACTIVE_PAID_BUDGET: ContextVar[PaidBudgetContext | None] = ContextVar(
    "golden_active_paid_budget",
    default=None,
)


@contextmanager
def activate_paid_budget(
    ledger: PaidBudgetLedger,
    task_id: str,
) -> Iterator[PaidBudgetContext]:
    if not isinstance(ledger, PaidBudgetLedger):
        raise TypeError("ledger must be a PaidBudgetLedger")
    normalized = task_id.strip()
    if not normalized:
        raise ValueError("paid budget context requires a task_id")
    context = PaidBudgetContext(ledger, normalized)
    token: Token[PaidBudgetContext | None] = _ACTIVE_PAID_BUDGET.set(context)
    try:
        yield context
    finally:
        _ACTIVE_PAID_BUDGET.reset(token)


def current_paid_budget_context() -> PaidBudgetContext | None:
    return _ACTIVE_PAID_BUDGET.get()


def require_paid_budget_context() -> PaidBudgetContext:
    context = current_paid_budget_context()
    if context is None:
        raise PaidBudgetConfigurationError(
            "live Golden model instrumentation requires an externally supplied paid budget"
        )
    return context


__all__ = [
    "_BUDGET_DENIAL_MESSAGE",
    "PaidBudgetConfigurationError",
    "PaidBudgetContext",
    "PaidBudgetLedger",
    "PaidBudgetReservation",
    "PaidModelBudget",
    "activate_paid_budget",
    "current_paid_budget_context",
    "require_paid_budget_context",
]
