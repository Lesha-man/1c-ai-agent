from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from math import isfinite
from time import monotonic

from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelFailure,
    ModelFailureKind,
    ModelGateway,
    ModelRequest,
    ModelStatus,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)


@dataclass(frozen=True, slots=True)
class ScriptedStep:
    response: RawModelResponse | None = None
    failure: ModelFailure | None = None
    expected_request: ModelRequest | None = None
    delay_seconds: float = 0.0

    def __post_init__(self) -> None:
        if (self.response is None) == (self.failure is None):
            raise ValueError("scripted step requires exactly one response or failure")
        if not isfinite(self.delay_seconds) or self.delay_seconds < 0:
            raise ValueError("scripted delay_seconds must be finite and non-negative")


class ScriptedModel(ModelGateway):
    """Deterministic offline model used by orchestrator and gateway tests."""

    def __init__(self, steps: tuple[ScriptedStep, ...]) -> None:
        self._steps = deque(steps)
        self._received: list[ModelRequest] = []

    @property
    def remaining_steps(self) -> int:
        return len(self._steps)

    @property
    def received_requests(self) -> tuple[ModelRequest, ...]:
        return tuple(self._received)

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        if not self._steps:
            raise AssertionError("scripted model has no remaining step")
        step = self._steps.popleft()
        self._received.append(request)
        if step.expected_request is not None and step.expected_request != request:
            raise AssertionError("scripted model received an unexpected request")

        started = monotonic()
        timeout = controls.effective_timeout_seconds()
        if timeout <= 0:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.TIMEOUT,
                message="model deadline elapsed before invocation",
                duration_seconds=0.0,
            )
        try:
            async with asyncio.timeout(timeout):
                if step.delay_seconds:
                    await asyncio.sleep(step.delay_seconds)
        except TimeoutError:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.TIMEOUT,
                message="model invocation exceeded its timeout/deadline",
                duration_seconds=monotonic() - started,
            )

        duration = monotonic() - started
        if step.failure is not None:
            return ModelTurnResult(
                status=ModelStatus.FAILED,
                duration_seconds=duration,
                failure=step.failure,
            )
        assert step.response is not None
        return normalize_response(request, step.response, duration_seconds=duration)
