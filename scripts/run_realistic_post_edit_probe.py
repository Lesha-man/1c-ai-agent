from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from scripts.run_realistic_luna_canary import (
    CANARY_MARKER,
    CANARY_MODEL,
    CANARY_REASONING_EFFORT,
    _attest_product_commit,
    _failure_reason_class,
    _load_prepared_inputs,
    _safe_operation_outcome,
    _trusted_source_identity,
)
from scripts.run_realistic_native_dump_probe import _safe_enterprise_classification

_PROBE_API_KEY_ENV = "ONEC_REALISTIC_POST_EDIT_PROBE_API_KEY"
_PROBE_TASK_ID = "realistic-luna-post-edit-probe"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Reproduce the exact localized code edit and compare Enterprise acceptance "
            "before and after UpdateDBCfg without invoking a model."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    parser.add_argument("--prepared-input", type=Path, required=True)
    return parser


def _exact_marker_repair(content: str) -> str:
    marker = f"[{CANARY_MARKER}]"
    if content.count(marker) != 1:
        raise RuntimeError("post-edit probe source does not contain exactly one canary marker")
    return content.replace(marker, "", 1)


def _print_enterprise_result(label: str, result: Any) -> None:
    classification = _safe_enterprise_classification(result)
    print(
        "Luna post-edit Enterprise probe: "
        f"phase={label} operation={_safe_operation_outcome(result)} "
        f"failure_signature={classification.failure_signature} "
        f"process_status_present={str(classification.process_status_present).lower()} "
        f"process_exit_code={classification.process_exit_code} "
        f"stderr_present={str(classification.stderr_present).lower()} "
        f"duration_seconds={float(getattr(result, 'duration_seconds', 0.0)):.3f}",
        flush=True,
    )


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from agent.change_policy import ChangeMode
    from integrations.local_runtime import create_new_local_session
    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import (
        ConfigurationCheckProfile,
        OneCCliAdapter,
        OneCCliSettings,
        configuration_check_profile_for_source_origin,
    )
    from tests.golden.live_runner import _require_product_platform
    from tests.realistic import runner as legacy
    from tests.realistic import shared_source_runner as shared
    from tests.realistic.private_tasks import compare_snapshot, prepare_source
    from tests.realistic.verification import configuration_target, verify_task_infobase
    from tools.acceptance_scenarios import CODE_ONLY_SMOKE_SCENARIO_ID
    from tools.onec import OperationScope, OperationStatus, ResourceRef, SourcePath
    from tools.workspace import WorkspacePath

    commit = _attest_product_commit(args.product_commit)
    profile, cf_sha256 = _trusted_source_identity()
    source = prepare_source(args.source_checkout)
    task, _content_paths, pristine = _load_prepared_inputs(
        args.prepared_input,
        commit=commit,
        profile=profile,
        cf_sha256=cf_sha256,
    )
    if not compare_snapshot(pristine, source.root).exact:
        raise RuntimeError("post-edit probe source changed after task preparation")

    target_path = legacy._required_string(task, "target_path")
    goal = legacy._required_string(task, "request")
    budget = legacy._required_mapping(task, "budget")
    max_seconds = legacy._required_float(budget, "max_seconds")
    target = configuration_target(source.root, target_path)
    deadline = legacy._TaskDeadline.start(max_seconds)

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    runtime_root = output / "runtime"
    runtime_root.mkdir()

    base = load_local_runtime_config(args.config)
    _require_product_platform(base, "8.3.27")
    config = replace(
        base,
        workspace_root=source.root,
        task_root=runtime_root,
        provider="openai",
        model=CANARY_MODEL,
        api_key_env=_PROBE_API_KEY_ENV,
        reasoning_effort=CANARY_REASONING_EFFORT,
        model_profiles=(),
        source_origin=f"private-profile:{profile}",
        source_revision=cf_sha256,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
        max_attempts=1,
        max_cycles=1,
        change_mode=ChangeMode.DIRECT,
        allow_direct_fallback=False,
    )

    previous_key = os.environ.get(_PROBE_API_KEY_ENV)
    os.environ[_PROBE_API_KEY_ENV] = "unused-post-edit-probe-key"
    seed: Any | None = None
    session: Any | None = None
    session_closed = False
    close_error: str | None = None
    cleanup_ok = False
    source_clean = False
    pre_update: Any | None = None
    pre_update_retry: Any | None = None
    update_result: Any | None = None
    post_update: Any | None = None
    independent_passed = False
    independent_reason: str | None = None
    exit_code = 1
    try:
        seed = shared._seed_shared_source(source.root, task)
        session = create_new_local_session(
            config,
            task_id=_PROBE_TASK_ID,
            goal=(
                "Deterministic localized code/Enterprise diagnostic only; "
                "model invocation is forbidden. " + goal
            ),
            now=legacy.utc_now(),
        )
        await shared._prepare_task_environment(
            session,
            config,
            args.baseline_infobase.resolve(strict=True),
            target_path,
            target,
            deadline,
            _PROBE_TASK_ID,
        )
        if session.enterprise is None:
            raise RuntimeError("post-edit probe has no Enterprise acceptance adapter")

        tools = cast(Any, session.recovery)._tools
        path = SourcePath(target_path)
        scope = OperationScope.partial((ResourceRef.from_target(target),))
        current_bytes = session.workspace.read_bytes(WorkspacePath(target_path))
        try:
            current_text = current_bytes.decode("utf-8-sig")
        except UnicodeError as exc:
            raise RuntimeError("post-edit probe target is not UTF-8 source") from exc
        repaired = _exact_marker_repair(current_text)

        controls = deadline.operation_controls(
            config.runtime_controls.operation,
            "exact source write",
        )
        written = await tools.write_text(path, repaired, controls)
        if written.status is not OperationStatus.SUCCEEDED:
            raise RuntimeError(
                f"post-edit probe exact source write failed ({_safe_operation_outcome(written)})"
            )

        controls = deadline.operation_controls(
            config.runtime_controls.operation,
            "partial code load",
        )
        loaded = await tools.load_changes((path,), scope, controls)
        if loaded.status is not OperationStatus.SUCCEEDED:
            raise RuntimeError(
                f"post-edit probe partial code load failed ({_safe_operation_outcome(loaded)})"
            )

        controls = deadline.operation_controls(
            config.runtime_controls.operation,
            "Designer check",
        )
        checked = await tools.check_configuration(controls)
        if checked.status is not OperationStatus.SUCCEEDED:
            raise RuntimeError(
                f"post-edit probe Designer check failed ({_safe_operation_outcome(checked)})"
            )

        controls = deadline.operation_controls(
            config.runtime_controls.operation,
            "pre-update Enterprise",
        )
        pre_update = await tools.run_test(CODE_ONLY_SMOKE_SCENARIO_ID, controls)
        _print_enterprise_result("pre-update", pre_update)
        if pre_update.status is OperationStatus.SUCCEEDED:
            close_error = await legacy._close_session(session)
            session_closed = True
            if close_error is not None:
                raise RuntimeError("post-edit probe product session close failed")

            remaining = deadline.require_remaining("independent verification")
            verification_config = config.with_overrides(
                operation_timeout_seconds=min(config.operation_timeout_seconds, remaining)
            )
            verifier_root = output / "independent-verifier"
            verifier_root.mkdir()
            independent_passed, independent_reason = await verify_task_infobase(
                verification_config,
                session,
                verifier_root,
                pristine,
                target_path,
                target,
            )
            print(
                "Luna post-edit independent verifier: "
                f"passed={str(independent_passed).lower()} "
                f"reason_class={_failure_reason_class(independent_reason) if independent_reason else 'none'} "
                "model_invocations=0",
                flush=True,
            )
            if not independent_passed:
                raise RuntimeError("post-edit independent verifier rejected repaired TEST")
            exit_code = 0
        else:
            controls = deadline.operation_controls(
                config.runtime_controls.operation,
                "pre-update Enterprise retry",
            )
            pre_update_retry = await tools.run_test(CODE_ONLY_SMOKE_SCENARIO_ID, controls)
            _print_enterprise_result("pre-update-retry", pre_update_retry)
            if pre_update_retry.status is not OperationStatus.SUCCEEDED:
                cli = OneCCliAdapter(
                    OneCCliSettings(
                        infobase_path=session.environment.infobase_path,
                        evidence_root=session.paths.evidence_root / "post-edit-update",
                        executable=session.environment.settings.onec_executable,
                        disposable_test_infobase=True,
                        configuration_check_profile=configuration_check_profile_for_source_origin(
                            config.source_origin
                        ),
                    )
                )
                controls = deadline.operation_controls(
                    config.runtime_controls.operation,
                    "post-edit UpdateDBCfg",
                )
                update_result = await cli.update_database(controls)
                print(
                    "Luna post-edit UpdateDBCfg probe: "
                    f"operation={_safe_operation_outcome(update_result)} "
                    f"duration_seconds={update_result.duration_seconds:.3f}",
                    flush=True,
                )
                if update_result.status is OperationStatus.SUCCEEDED:
                    controls = deadline.operation_controls(
                        config.runtime_controls.operation,
                        "post-update Enterprise",
                    )
                    post_update = await tools.run_test(CODE_ONLY_SMOKE_SCENARIO_ID, controls)
                    _print_enterprise_result("post-update", post_update)
            # Any first-run pre-update failure must block paid model use for diagnosis.
            exit_code = 1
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

    pre = "not-run" if pre_update is None else _safe_operation_outcome(pre_update)
    retry = "not-run" if pre_update_retry is None else _safe_operation_outcome(pre_update_retry)
    update = "not-run" if update_result is None else _safe_operation_outcome(update_result)
    post = "not-run" if post_update is None else _safe_operation_outcome(post_update)
    independent = "passed" if independent_passed else "not-passed"
    print(
        "Luna post-edit probe result: "
        f"pre_update={pre} pre_update_retry={retry} update={update} post_update={post} "
        f"independent={independent} cleanup={str(cleanup_ok).lower()} "
        f"source_clean={str(source_clean).lower()} close_error={close_error or 'none'} "
        "model_invocations=0",
        flush=True,
    )
    if not cleanup_ok or not source_clean or close_error is not None:
        return 1
    return exit_code


def main() -> int:
    try:
        return asyncio.run(_run(_parser().parse_args()))
    except Exception as exc:  # noqa: BLE001
        print(
            f"Luna post-edit probe error: class={type(exc).__name__} model_invocations=0",
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
