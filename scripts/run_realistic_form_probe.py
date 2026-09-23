from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from scripts import run_realistic_form_canary as form_canary
from scripts import run_realistic_luna_canary as localized
from tests.realistic.luna_form_task import (
    FORM_CANARY_TASK_ID,
    build_form_plan,
    form_request_from_task,
)

_PROBE_API_KEY_ENV = "ONEC_REALISTIC_FORM_PROBE_API_KEY"
_PROBE_TASK_ID = "realistic-luna-form-probe"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Execute the prepared managed-form canary deterministically through the production "
            "FormExecutor and Enterprise verifier without invoking a model."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    parser.add_argument("--prepared-input", type=Path, required=True)
    return parser


def _bounded_error_text(value: object, *, limit: int = 512) -> str:
    text = " ".join(str(value).split())
    return text[:limit] if text else "none"


def _production_form_executor(orchestrator: Any) -> Any:
    """Compatibility seam delegating to the shared extension-aware resolver."""

    return form_canary._production_form_executor(orchestrator)


def _disable_paid_review_for_unpaid_probe(executor: Any) -> None:
    review = getattr(executor, "_before_load_review", None)
    if not callable(review):
        raise RuntimeError("managed-form probe production final-review seam is unavailable")
    executor._before_load_review = None


def _forbid_model_calls(session: Any) -> None:
    from tests.realistic import shared_source_runner as shared

    for model in shared._provider_models(session):

        async def forbidden(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("deterministic managed-form probe must not invoke a model")

        model.invoke = forbidden


def _instrument_platform_tools(tools: Any, counters: dict[str, int]) -> None:
    for name in (
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
        "run_test",
    ):
        original = getattr(tools, name)

        async def observed(
            *args: Any,
            _name: str = name,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            counters[_name] = counters.get(_name, 0) + 1
            invocation = counters[_name]
            print(
                "Luna managed-form deterministic operation: "
                f"name={_name} invocation={invocation} state=started",
                flush=True,
            )
            try:
                result = await _original(*args, **kwargs)
            except Exception as exc:
                print(
                    "Luna managed-form deterministic operation: "
                    f"name={_name} invocation={invocation} state=raised "
                    f"class={type(exc).__name__} message={_bounded_error_text(exc)}",
                    flush=True,
                )
                raise
            status = getattr(getattr(result, "status", None), "value", "unknown")
            print(
                "Luna managed-form deterministic operation: "
                f"name={_name} invocation={invocation} state=completed "
                f"status={status} succeeded={str(bool(getattr(result, 'succeeded', False))).lower()}",
                flush=True,
            )
            if _name == "run_test":
                counters["run_test_succeeded"] = counters.get("run_test_succeeded", 0) + int(
                    bool(getattr(result, "succeeded", False))
                )
            return result

        setattr(tools, name, observed)


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from agent.change_policy import ChangeMode, MutationTarget
    from agent.verifier import AcceptanceVerifier
    from integrations.change_mode import PolicyAwareInitialAuthor
    from integrations.local_runtime import create_new_local_session
    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import ConfigurationCheckProfile
    from integrations.scoped_workspace import ScopedRuntimeWorkspace
    from tests.golden.live_runner import _require_product_platform
    from tests.realistic import runner as legacy
    from tests.realistic import shared_source_runner as shared
    from tests.realistic.private_tasks import compare_snapshot, prepare_source
    from tests.realistic.verification import (
        configuration_target,
        verify_task_extension_infobase,
    )
    from tools.onec import OneCTools

    commit = localized._attest_product_commit(args.product_commit)
    profile, cf_sha256 = localized._trusted_source_identity()
    source = prepare_source(args.source_checkout)
    task, _content_paths, pristine, prepared_extension = form_canary._load_prepared_inputs(
        args.prepared_input,
        commit=commit,
        profile=profile,
        cf_sha256=cf_sha256,
    )
    if not compare_snapshot(pristine, source.root).exact:
        raise RuntimeError("managed-form probe source changed after task preparation")
    request = form_request_from_task(task)
    target_path = legacy._required_string(task, "target_path")
    target = configuration_target(source.root, target_path)
    budget = legacy._required_mapping(task, "budget")
    deadline = legacy._TaskDeadline.start(legacy._required_float(budget, "max_seconds"))

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    runtime_root = output / "runtime"
    runtime_root.mkdir()

    base = load_local_runtime_config(args.config)
    _require_product_platform(base, "8.3.27")
    extension_template = prepared_extension.root
    config = replace(
        base,
        workspace_root=source.root,
        task_root=runtime_root,
        provider="openai",
        model=localized.CANARY_MODEL,
        api_key_env=_PROBE_API_KEY_ENV,
        reasoning_effort=localized.CANARY_REASONING_EFFORT,
        model_profiles=(),
        source_origin=f"private-profile:{profile}",
        source_revision=cf_sha256,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
        max_attempts=1,
        max_cycles=1,
        change_mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=False,
        extension_source_root=extension_template,
        extension_name=form_canary._FORM_EXTENSION_NAME,
    )

    previous_key = os.environ.get(_PROBE_API_KEY_ENV)
    os.environ[_PROBE_API_KEY_ENV] = "unused-managed-form-probe-key"
    seed: Any | None = None
    session: Any | None = None
    session_closed = False
    close_error: str | None = None
    cleanup_ok = False
    source_clean = False
    independent_passed = False
    independent_reason: str | None = None
    execution_ok = False
    verification_ok = False
    counters: dict[str, int] = {}
    stage = "seed-shared-source"
    try:
        seed = shared._seed_shared_source(source.root, task)
        stage = "attest-prepared-extension"
        form_canary._attest_prepared_extension_template(
            source.root,
            prepared_extension,
            request,
        )
        stage = "create-session"
        session = create_new_local_session(
            config,
            task_id=FORM_CANARY_TASK_ID,
            goal=legacy._required_string(task, "request"),
            now=legacy.utc_now(),
        )
        _forbid_model_calls(session)
        stage = "prepare-task-environment"
        await shared._prepare_task_environment(
            session,
            config,
            args.baseline_infobase.resolve(strict=True),
            target_path,
            target,
            deadline,
            _PROBE_TASK_ID,
            bootstrap_task_extension=True,
        )
        tools = cast(Any, session.recovery)._tools
        _instrument_platform_tools(tools, counters)

        stage = "build-form-plan"
        now = legacy.utc_now()
        state, plan = build_form_plan(task, now=now)

        stage = "persist-form-plan"
        session.store.save_state(state)
        session.store.save_plan(plan)

        stage = "prepare-change-target"
        policy_author = getattr(session.runner, "_authoring", None)
        if not isinstance(policy_author, PolicyAwareInitialAuthor):
            raise TypeError("managed-form probe has no production change-target policy")
        runtime_workspace = session.workspace
        if not isinstance(runtime_workspace, ScopedRuntimeWorkspace):
            raise TypeError("managed-form probe has no scoped runtime workspace")
        policy = await policy_author.prepare_target(state, plan)
        if (
            policy.decision.value != "succeeded"
            or runtime_workspace.mutation_target is not MutationTarget.EXTENSION
        ):
            raise RuntimeError("managed-form probe could not bind the production extension target")

        stage = "resolve-form-executor"
        executor = form_canary._production_form_executor(session.runner._orchestrator)
        _disable_paid_review_for_unpaid_probe(executor)

        controls = deadline.operation_controls(
            config.runtime_controls.operation,
            "semantic managed-form execution",
        )
        stage = "execute-form-plan"
        execution = await executor.execute(
            state,
            plan,
            attempt_id=f"{_PROBE_TASK_ID}-attempt-1",
            now=legacy.utc_now(),
            controls=controls,
        )
        execution_ok = execution.decision.value == "succeeded"
        retryability = getattr(execution.retryability, "value", "none")
        print(
            "Luna managed-form deterministic execution: "
            f"decision={execution.decision.value} state={execution.state.status.value} "
            f"rolled_back={str(execution.rolled_back).lower()} retryability={retryability} "
            f"reason={_bounded_error_text(execution.reason)} "
            f"control={request.control_name} model_invocations=0",
            flush=True,
        )
        if not execution_ok:
            raise RuntimeError("production FormExecutor rejected deterministic managed-form task")

        stage = "acceptance-verification"
        controls = deadline.operation_controls(
            config.runtime_controls.operation,
            "managed-form acceptance verification",
        )
        report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
            execution.state,
            plan,
            now=legacy.utc_now(),
            controls=controls,
        )
        verification_ok = report.completed and report.state.status.value == "completed"
        print(
            "Luna managed-form deterministic verification: "
            f"completed={str(report.completed).lower()} state={report.state.status.value} "
            f"criteria={','.join(item.outcome.value for item in report.results)} "
            f"enterprise_succeeded={counters.get('run_test_succeeded', 0)} model_invocations=0",
            flush=True,
        )
        if not verification_ok or counters.get("run_test_succeeded", 0) < 1:
            raise RuntimeError("managed-form Enterprise field-usability verification failed")
        if counters.get("update_database", 0) < 1:
            raise RuntimeError("managed-form deterministic execution did not run UpdateDBCfg")
        if counters.get("dump_objects", 0) < 2 or counters.get("load_changes", 0) < 1:
            raise RuntimeError("managed-form deterministic execution missed dump/load lifecycle")

        stage = "close-product-session"
        close_error = await legacy._close_session(session)
        session_closed = True
        if close_error is not None:
            raise RuntimeError("managed-form probe product session close failed")

        stage = "independent-verification"
        remaining = deadline.require_remaining("independent managed-form verification")
        verification_config = config.with_overrides(
            operation_timeout_seconds=min(config.operation_timeout_seconds, remaining)
        )
        verifier_root = output / "independent-verifier"
        verifier_root.mkdir()
        independent_passed, independent_reason = await verify_task_extension_infobase(
            verification_config,
            session,
            verifier_root,
            pristine,
            target_path,
            target,
        )
        print(
            "Luna managed-form independent verifier: "
            f"passed={str(independent_passed).lower()} "
            f"reason_class={localized._failure_reason_class(independent_reason) if independent_reason else 'none'} "
            "model_invocations=0",
            flush=True,
        )
        if not independent_passed:
            raise RuntimeError("independent verifier rejected deterministic managed-form TEST")
    except Exception as exc:
        print(
            "Luna managed-form probe diagnostic: "
            f"stage={stage} class={type(exc).__name__} message={_bounded_error_text(exc)} "
            f"dumps={counters.get('dump_objects', 0)} loads={counters.get('load_changes', 0)} "
            f"checks={counters.get('check_configuration', 0)} "
            f"updates={counters.get('update_database', 0)} enterprise={counters.get('run_test', 0)} "
            "model_invocations=0",
            flush=True,
        )
        raise
    finally:
        if session is not None and not session_closed:
            close_error = await legacy._close_session(session)
        if session is not None and seed is not None:
            cleanup_ok = shared._cleanup_shared_session(session, seed)
        elif seed is not None:
            cleanup_ok = shared._restore_seed(seed)
        try:
            source_clean = compare_snapshot(pristine, source.root).exact
        except Exception:  # noqa: BLE001
            source_clean = False
        if previous_key is None:
            os.environ.pop(_PROBE_API_KEY_ENV, None)
        else:
            os.environ[_PROBE_API_KEY_ENV] = previous_key

    print(
        "Luna managed-form probe result: "
        f"execution={str(execution_ok).lower()} verification={str(verification_ok).lower()} "
        f"independent={str(independent_passed).lower()} dumps={counters.get('dump_objects', 0)} "
        f"loads={counters.get('load_changes', 0)} checks={counters.get('check_configuration', 0)} "
        f"updates={counters.get('update_database', 0)} enterprise={counters.get('run_test', 0)} "
        f"cleanup={str(cleanup_ok).lower()} source_clean={str(source_clean).lower()} "
        f"close_error={close_error or 'none'} model_invocations=0",
        flush=True,
    )
    return int(
        not (
            execution_ok
            and verification_ok
            and independent_passed
            and cleanup_ok
            and source_clean
            and close_error is None
        )
    )


def main() -> int:
    try:
        return asyncio.run(_run(_parser().parse_args()))
    except Exception as exc:  # noqa: BLE001
        print(
            "Luna managed-form probe error: "
            f"class={type(exc).__name__} message={_bounded_error_text(exc)} model_invocations=0",
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
