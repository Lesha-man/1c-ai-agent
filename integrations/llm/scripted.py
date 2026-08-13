from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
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
        if self.response is not None and not isinstance(self.response, RawModelResponse):
            raise TypeError("scripted response must be RawModelResponse")
        if self.failure is not None and not isinstance(self.failure, ModelFailure):
            raise TypeError("scripted failure must be ModelFailure")
        if self.expected_request is not None and not isinstance(
            self.expected_request, ModelRequest
        ):
            raise TypeError("scripted expected_request must be ModelRequest")
        if isinstance(self.delay_seconds, bool) or not isinstance(self.delay_seconds, (int, float)):
            raise TypeError("scripted delay_seconds must be a number")
        if not isfinite(float(self.delay_seconds)) or self.delay_seconds < 0:
            raise ValueError("scripted delay_seconds must be finite and non-negative")


class ScriptedModel(ModelGateway):
    """Deterministic offline model used by orchestrator and gateway tests."""

    def __init__(self, steps: tuple[ScriptedStep, ...]) -> None:
        if not isinstance(steps, tuple) or any(
            not isinstance(item, ScriptedStep) for item in steps
        ):
            raise TypeError("scripted model steps must be a tuple of ScriptedStep values")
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
        if not isinstance(request, ModelRequest):
            raise TypeError("scripted request must be ModelRequest")
        if not isinstance(controls, ModelControls):
            raise TypeError("scripted controls must be ModelControls")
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

        normalization_task: asyncio.Task[ModelTurnResult] | None = None
        try:
            async with asyncio.timeout(timeout):
                if step.delay_seconds:
                    await asyncio.sleep(step.delay_seconds)
                if step.failure is not None:
                    return ModelTurnResult.failed(
                        kind=step.failure.kind,
                        message=step.failure.message,
                        duration_seconds=monotonic() - started,
                    )
                assert step.response is not None
                normalization_task = asyncio.create_task(
                    asyncio.to_thread(
                        normalize_response,
                        request,
                        step.response,
                        duration_seconds=0.0,
                    )
                )
                result = await asyncio.shield(normalization_task)
        except TimeoutError:
            if normalization_task is not None:
                await _drain_owned_worker(normalization_task)
            return ModelTurnResult.failed(
                kind=ModelFailureKind.TIMEOUT,
                message="model invocation exceeded its timeout/deadline",
                duration_seconds=monotonic() - started,
            )
        except asyncio.CancelledError:
            if normalization_task is not None:
                await _drain_owned_worker(normalization_task)
            raise
        return result.with_duration(monotonic() - started)


async def _drain_owned_worker(task: asyncio.Task[ModelTurnResult]) -> None:
    """Do not return while an invocation-owned to_thread normalization is still running."""

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            return
    if not task.cancelled():
        with suppress(Exception):
            task.result()
