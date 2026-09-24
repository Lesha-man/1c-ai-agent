from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.realistic.instrumentation import (
    _classify_luna_write_proposal,
    _safe_enterprise_process_status,
    _safe_stage_outcome,
    instrument_realistic_discovery,
)


def _result(
    decision: str,
    reason: str,
    *,
    model_failure: str | None = None,
) -> SimpleNamespace:
    failure = (
        None
        if model_failure is None
        else SimpleNamespace(kind=SimpleNamespace(value=model_failure))
    )
    return SimpleNamespace(
        decision=SimpleNamespace(value=decision),
        reason=reason,
        model_failure=failure,
    )


def test_realistic_stage_outcome_is_bounded_and_does_not_echo_reason() -> None:
    secret = "DO-NOT-ECHO-MODEL-CONTENT"
    outcome = _safe_stage_outcome(
        _result(
            "blocked",
            f"invalid initial implementation model output: {secret}",
            model_failure="malformed_output",
        )
    )

    assert outcome == "blocked:authoring-invalid-output:model-malformed_output"
    assert secret not in outcome


def test_realistic_stage_outcome_classifies_form_planner_validation_safely() -> None:
    secret = "PRIVATE-FORM-TARGET"
    cases = {
        f"semantic form target is not canonical: {secret}": "planner-semantic-form-target-canonical",
        (
            f"semantic form plan requires one exact partial-load step for {secret}"
        ): "planner-semantic-form-partial-load-step",
        (
            f"form/mixed change requires a required Enterprise acceptance criterion {secret}"
        ): "planner-semantic-form-enterprise-criterion",
        (
            f"form-only plan cannot pre-authorize UpdateDBCfg; actual diff policy decides {secret}"
        ): "planner-semantic-form-update-preauthorized",
        (
            f"step '{secret}' mutates flag contradicts semantic capability effects"
        ): "planner-semantic-step-effects",
        (
            f"criterion '{secret}' lacks matching verification"
        ): "planner-semantic-criterion-verification-missing",
        (
            f"verification '{secret}' kind does not match criterion 'criterion' verification kind"
        ): "planner-semantic-criterion-verification-kind",
        (
            f"managed-form acceptance object target must match the validated form intent {secret}"
        ): "planner-semantic-form-acceptance-object",
        (
            f"managed-form acceptance must assert the validated changed control identity {secret}"
        ): "planner-semantic-form-acceptance-assert",
        (
            f"acceptance expected value '{secret}' is not grounded in the user goal"
        ): "planner-semantic-acceptance-expected-grounding",
    }

    for detail, expected in cases.items():
        outcome = _safe_stage_outcome(
            _result("blocked", f"planner semantic validation failed: {detail}")
        )
        assert outcome == f"blocked:{expected}:model-none"
        assert secret not in outcome


def test_realistic_stage_outcome_classifies_executor_semantic_validation_safely() -> None:
    secret = "PRIVATE-STEP-ID"
    outcome = _safe_stage_outcome(
        _result(
            "blocked",
            f"step '{secret}' mutates flag contradicts semantic capability effects",
        )
    )

    assert outcome == "blocked:executor-semantic-step-effects:model-none"
    assert secret not in outcome


def test_realistic_stage_outcome_classifies_planner_validation_without_echoing_detail() -> None:
    secret = "PRIVATE-PLAN-VALIDATOR-DETAIL"
    outcome = _safe_stage_outcome(
        _result(
            "blocked",
            f"planner semantic validation failed: {secret}",
        )
    )

    assert outcome == "blocked:planner-semantic-other:model-none"
    assert secret not in outcome


def test_realistic_stage_outcome_classifies_pre_write_capability_block() -> None:
    outcome = _safe_stage_outcome(
        _result(
            "blocked",
            "required semantic capabilities are unavailable: run_test: hidden detail",
        )
    )

    assert outcome == "blocked:capability-unavailable:model-none"
    assert "hidden detail" not in outcome


def test_realistic_stage_outcome_splits_executor_capability_boundaries() -> None:
    implementation = _safe_stage_outcome(
        _result(
            "blocked",
            "code-only executor does not support implementation capabilities: read_text",
        )
    )
    extension = _safe_stage_outcome(
        _result(
            "blocked",
            "code-only executor does not support extension source edits",
        )
    )

    assert implementation == "blocked:executor-implementation-capability:model-none"
    assert extension == "blocked:executor-extension-source:model-none"
    assert "read_text" not in implementation


def test_realistic_write_proposal_classifies_exact_marker_removal_across_newlines() -> None:
    before = (
        'Процедура Тест()\r\n    Сообщить("Привет[BenchmarkLunaBroken]");\r\nКонецПроцедуры\r\n'
    )
    proposed = 'Процедура Тест()\n    Сообщить("Привет");\nКонецПроцедуры\n'

    assert _classify_luna_write_proposal(before, proposed) == "exact-marker-removal"


def test_realistic_write_proposal_ignores_utf8_bom_representation() -> None:
    before = (
        'Процедура Тест()\r\n    Сообщить("Привет[BenchmarkLunaBroken]");\r\nКонецПроцедуры\r\n'
    )
    proposed = '\ufeffПроцедура Тест()\n    Сообщить("Привет");\nКонецПроцедуры\n'

    assert _classify_luna_write_proposal(before, proposed) == "exact-marker-removal"


def test_realistic_write_proposal_detects_other_changes_without_echoing_content() -> None:
    before = 'Сообщить("Привет[BenchmarkLunaBroken]");\n'

    assert (
        _classify_luna_write_proposal(before, 'Сообщить("Другое");\n')
        == "marker-removed-with-other-changes"
    )
    assert _classify_luna_write_proposal(before, before) == "marker-still-present"


def test_realistic_enterprise_process_status_uses_only_public_status_fields() -> None:
    secret = "DO-NOT-ECHO-ENTERPRISE-STDERR"
    result = SimpleNamespace(
        diagnostics=(
            SimpleNamespace(
                code="enterprise.process-status",
                message=(
                    "started=true exit_code=23 timed_out=false cancelled=false "
                    "termination_confirmed=true stdout_present=false stderr_present=true"
                ),
                raw_excerpt=secret,
            ),
        )
    )

    status = _safe_enterprise_process_status(result)

    assert status == (True, "23", True)
    assert secret not in repr(status)


@pytest.mark.asyncio
async def test_realistic_instrumentation_records_sanitized_planner_outcome(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "PRIVATE-PLANNER-DETAIL"

    class Planner:
        async def plan(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                f"planner semantic validation failed: {secret}",
            )

    class Orchestrator:
        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result("blocked", "attempt budget exhausted")

    planner = Planner()
    session = SimpleNamespace(
        task_id="realistic-planner-diagnostic",
        runner=SimpleNamespace(
            _planner=planner,
            _authoring=None,
            _orchestrator=Orchestrator(),
        ),
    )
    discovery = SimpleNamespace(
        candidates=(),
        snippets=(),
        context_bytes=0,
        estimated_context_tokens=0,
        truncated=False,
    )

    telemetry = instrument_realistic_discovery(cast(Any, session))
    await cast(Any, planner).plan(
        object(),
        discovery,
        now="2026-09-23T00:00:00Z",
    )

    assert telemetry.planner_outcomes == ["blocked:planner-semantic-other:model-none"]
    output = capsys.readouterr().out
    assert "stage=planner outcome=blocked:planner-semantic-other:model-none" in output
    assert secret not in output


@pytest.mark.asyncio
async def test_realistic_instrumentation_records_authoring_executor_and_orchestrator(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Planner:
        async def plan(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("planner is not exercised by this diagnostic regression")

    class Authoring:
        async def author(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "succeeded",
                "initial implementation patches validated against current authorized sources",
            )

    class Executor:
        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                "required semantic capabilities are unavailable: run_test: hidden detail",
            )

    class Orchestrator:
        def __init__(self) -> None:
            self._executor = Executor()

        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                "required semantic capabilities are unavailable: run_test: hidden detail",
            )

    authoring = Authoring()
    orchestrator = Orchestrator()
    session = SimpleNamespace(
        task_id="realistic-stage-regression",
        runner=SimpleNamespace(
            _planner=Planner(),
            _authoring=authoring,
            _orchestrator=orchestrator,
        ),
    )

    telemetry = instrument_realistic_discovery(cast(Any, session))
    await cast(Any, authoring).author()
    await cast(Any, orchestrator._executor).execute()
    await cast(Any, orchestrator).run()

    assert telemetry.authoring_outcomes == ["succeeded:other-30e7ffa62b2e:model-none"]
    assert telemetry.executor_outcomes == ["blocked:capability-unavailable:model-none"]
    assert telemetry.orchestrator_outcomes == ["blocked:capability-unavailable:model-none"]
    assert telemetry.write_proposal_outcomes == []
    assert telemetry.enterprise_backend_outcomes == []
    output = capsys.readouterr().out
    assert "stage=authoring" in output
    assert "stage=executor" in output
    assert "stage=orchestrator" in output
    assert "hidden detail" not in output


@pytest.mark.asyncio
async def test_realistic_instrumentation_observes_nested_routing_form_executor(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "PRIVATE-STEP-ID"

    class Planner:
        async def plan(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("planner is not exercised by this diagnostic regression")

    class Executor:
        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                f"step '{secret}' mutates flag contradicts semantic capability effects",
            )

    class Routing:
        def __init__(self) -> None:
            self._base = SimpleNamespace()
            self._extension = SimpleNamespace(_form_executor=Executor())

        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                f"step '{secret}' mutates flag contradicts semantic capability effects",
            )

    routing = Routing()
    session = SimpleNamespace(
        task_id="realistic-routing-form-diagnostic",
        runner=SimpleNamespace(
            _planner=Planner(),
            _authoring=None,
            _orchestrator=routing,
        ),
    )

    telemetry = instrument_realistic_discovery(cast(Any, session))
    await cast(Any, routing._extension._form_executor).execute()
    await cast(Any, routing).run()

    expected = "blocked:executor-semantic-step-effects:model-none"
    assert telemetry.executor_outcomes == [expected]
    assert telemetry.orchestrator_outcomes == [expected]
    output = capsys.readouterr().out
    assert "stage=executor outcome=" + expected in output
    assert secret not in output


@pytest.mark.asyncio
async def test_realistic_instrumentation_observes_wrapped_routing_form_executor(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Planner:
        async def plan(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("planner is not exercised by this diagnostic regression")

    class Executor:
        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                "form attempt requires executing TaskState",
            )

    class Routing:
        def __init__(self) -> None:
            self._base = SimpleNamespace()
            self._extension = SimpleNamespace(_form_executor=Executor())

        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result(
                "blocked",
                "form attempt requires executing TaskState",
            )

    class Wrapper:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return await self._inner.run(*_args, **_kwargs)

    routing = Routing()
    wrapped = Wrapper(Wrapper(routing))
    session = SimpleNamespace(
        task_id="realistic-wrapped-routing-form-diagnostic",
        runner=SimpleNamespace(
            _planner=Planner(),
            _authoring=None,
            _orchestrator=wrapped,
        ),
    )

    telemetry = instrument_realistic_discovery(cast(Any, session))
    await cast(Any, routing._extension._form_executor).execute()

    assert telemetry.executor_outcomes == ["blocked:form-state:model-none"]
    output = capsys.readouterr().out
    assert "stage=executor outcome=blocked:form-state:model-none" in output


@pytest.mark.asyncio
async def test_realistic_stage_instrumentation_never_blocks_missing_private_executor(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Planner:
        async def plan(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("planner is not exercised by this diagnostic regression")

    class Authoring:
        async def author(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result("succeeded", "authoring completed")

    class Orchestrator:
        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return _result("blocked", "attempt budget exhausted")

    authoring = Authoring()
    orchestrator = Orchestrator()
    session = SimpleNamespace(
        task_id="realistic-stage-missing-executor",
        runner=SimpleNamespace(
            _planner=Planner(),
            _authoring=authoring,
            _orchestrator=orchestrator,
        ),
    )

    telemetry = instrument_realistic_discovery(cast(Any, session))
    await cast(Any, authoring).author()
    await cast(Any, orchestrator).run()

    assert telemetry.authoring_outcomes == ["succeeded:other-78401dcbee54:model-none"]
    assert telemetry.executor_outcomes == []
    assert telemetry.orchestrator_outcomes == ["blocked:attempt-budget:model-none"]
    output = capsys.readouterr().out
    assert "stage=executor unavailable" in output
