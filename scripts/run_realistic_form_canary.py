from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from scripts import run_realistic_luna_canary as localized
from tests.realistic.luna_form_task import (
    FORM_CANARY_SECONDS,
    form_request_from_task,
    prepare_form_canary_task,
)

FORM_CANARY_MAX_MODEL_TURNS = 6
FORM_CANARY_MAX_INPUT_TOKENS = 1_500_000
FORM_CANARY_MAX_OUTPUT_TOKENS = 96_000
_PREPARED_SCHEMA_VERSION = 3
_MAX_PREPARED_BYTES = 16 * 1024 * 1024
_PREPARED_SHA256_ENV = "LUNA_CANARY_TASK_PREPARED_SHA256"
_FORM_EXTENSION_NAME = "OneCAILunaCanary"
_CFE_INIT_RELATIVE = Path(".claude/skills/cfe-init/scripts/cfe-init.ps1")
_EXTENSION_TEMPLATE_TIMEOUT_SECONDS = 120.0
_PREPARED_EXTENSION_CONTAINER = "managed-form-extension-prepared"
_PREMODEL_FORM_BORROW_TIMEOUT_SECONDS = 900.0


@dataclass(frozen=True, slots=True)
class PreparedFormExtensionTemplate:
    root: Path
    source_fingerprint: str
    binding_identity_sha256: str



def _prepare_task_extension_template(
    base_source: Path,
    skills_root: Path,
    output_root: Path,
) -> Path:
    base = base_source.resolve(strict=True)
    skills = skills_root.resolve(strict=True)
    destination = output_root / "extension-template"
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("refusing to reuse Luna managed-form extension template")
    script = skills / _CFE_INIT_RELATIVE
    if not script.is_file() or script.is_symlink():
        raise RuntimeError("pinned cfe-init script is unavailable")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        raise RuntimeError("PowerShell is required for Luna managed-form extension preparation")

    environment = os.environ.copy()
    for name in (
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ONEC_PAID_MODEL_BROKER_URL",
        "OPENAI_PROXY_URL",
    ):
        environment.pop(name, None)
    command = (
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-Name",
        _FORM_EXTENSION_NAME,
        "-ConfigPath",
        str(base),
        "-OutputDir",
        str(destination),
        "-Purpose",
        "Patch",
        "-NoRole",
    )
    try:
        completed = subprocess.run(
            command,
            cwd=script.parent,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_EXTENSION_TEMPLATE_TIMEOUT_SECONDS,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("pinned cfe-init could not prepare Luna task extension") from exc

    log = output_root / "extension-template-preparation.log"
    log.write_text(
        f"stdout:\n{completed.stdout}\n\nstderr:\n{completed.stderr}\n",
        encoding="utf-8",
    )
    if completed.returncode != 0:
        detail = " ".join(completed.stderr.split())[-1024:]
        raise RuntimeError(
            "pinned cfe-init failed while preparing Luna task extension"
            + (f": {detail}" if detail else "")
        )
    configuration = destination / "Configuration.xml"
    if not configuration.is_file() or configuration.is_symlink():
        raise RuntimeError("pinned cfe-init did not create a valid task extension")
    return destination



def _prepared_extension_template_root(prepared_state: Path) -> Path:
    return prepared_state.parent / _PREPARED_EXTENSION_CONTAINER / "extension-template"


def _require_sha256(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise RuntimeError(f"{label} must be SHA-256 text")
    digest = value.strip().casefold()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise RuntimeError(f"{label} must be SHA-256")
    return digest


def _attest_prepared_extension_template(
    base_root: Path,
    prepared: PreparedFormExtensionTemplate,
    request: Any,
) -> None:
    from integrations.effective_configuration import source_tree_fingerprint
    from integrations.extension_form_target import assess_extension_form_target

    try:
        actual = source_tree_fingerprint(prepared.root)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "prepared managed-form extension template is unsafe or unreadable"
        ) from exc
    if actual != prepared.source_fingerprint:
        raise RuntimeError("prepared managed-form extension template fingerprint changed")
    assessment = assess_extension_form_target(
        base_root,
        prepared.root,
        request.target,
        request.form_name,
    )
    if (
        not assessment.supported
        or not assessment.representation_present
        or assessment.binding is None
        or assessment.binding.identity_sha256 != prepared.binding_identity_sha256
    ):
        raise RuntimeError(
            "prepared managed-form extension template disagrees with the exact seeded base"
        )


def _attest_prepared_extension_for_task(
    source_root: Path,
    task: dict[str, Any],
    prepared: PreparedFormExtensionTemplate,
) -> None:
    from tests.realistic import shared_source_runner as shared

    request = form_request_from_task(task)
    seed = shared._seed_shared_source(source_root, task)
    try:
        _attest_prepared_extension_template(source_root, prepared, request)
    except BaseException as exc:
        if not shared._restore_seed(seed):
            exc.add_note("managed-form prepared-template seed restoration also failed")
        raise
    if not shared._restore_seed(seed):
        raise RuntimeError("managed-form prepared-template seed restoration failed")


async def _prepare_reusable_extension_template(
    source_root: Path,
    task: dict[str, Any],
    *,
    skills_root: Path,
    prepared_state: Path,
) -> PreparedFormExtensionTemplate:
    from integrations.cc_1c_skills.extension_forms import PinnedExtensionFormMaterializer
    from integrations.effective_configuration import source_tree_fingerprint
    from integrations.extension_form_target import assess_extension_form_target
    from integrations.onec_cli import AsyncOwnedProcessRunner
    from tests.realistic import shared_source_runner as shared
    from tools.onec import OperationControls

    container = prepared_state.parent / _PREPARED_EXTENSION_CONTAINER
    if container.exists() or container.is_symlink():
        raise RuntimeError("refusing to reuse prepared managed-form extension container")
    container.mkdir()
    request = form_request_from_task(task)
    seed = shared._seed_shared_source(source_root, task)
    prepared: PreparedFormExtensionTemplate | None = None
    try:
        extension_root = _prepare_task_extension_template(source_root, skills_root, container)
        assessment = assess_extension_form_target(
            source_root,
            extension_root,
            request.target,
            request.form_name,
        )
        if not assessment.supported or assessment.binding is None:
            raise RuntimeError(
                "managed-form target is not eligible for prepared extension adoption"
            )
        materializer = PinnedExtensionFormMaterializer(
            source_root,
            extension_root,
            skills_root,
            AsyncOwnedProcessRunner(),
        )
        result = await materializer.ensure_adopted(
            assessment.binding,
            controls=OperationControls(
                timeout_seconds=_PREMODEL_FORM_BORROW_TIMEOUT_SECONDS
            ),
        )
        if not result.succeeded or result.receipt is None:
            failure = getattr(result, "failure", None)
            kind = getattr(getattr(failure, "kind", None), "value", "unknown")
            raise RuntimeError(f"pre-model managed-form extension adoption failed: {kind}")
        prepared = PreparedFormExtensionTemplate(
            extension_root,
            source_tree_fingerprint(extension_root),
            assessment.binding.identity_sha256,
        )
        _attest_prepared_extension_template(source_root, prepared, request)
    except BaseException as exc:
        if not shared._restore_seed(seed):
            exc.add_note("managed-form pre-model seed restoration also failed")
        raise
    if not shared._restore_seed(seed):
        raise RuntimeError("managed-form pre-model seed restoration failed")
    assert prepared is not None
    return prepared

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run one bounded semantic managed-form task through the realistic owner-CF "
            "production runtime with GPT-5.6 Luna."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    preparation = parser.add_mutually_exclusive_group()
    preparation.add_argument("--prepare-output", type=Path)
    preparation.add_argument("--prepared-input", type=Path)
    return parser


async def _derive_form_inputs(
    source_checkout: Path,
    cf_sha256: str,
    *,
    skills_root: Path,
    operation_timeout_seconds: float,
) -> tuple[Any, dict[str, Any], tuple[str, ...], dict[str, str]]:
    from tests.realistic import shared_source_runner as shared
    from tests.realistic.private_tasks import derive_tasks, prepare_source
    from tests.realistic.source_search_warmup import warm_realistic_source_search

    await warm_realistic_source_search(source_checkout, cf_sha256)
    started = shared._phase_started("benchmark", "source-index")
    source = prepare_source(source_checkout)
    shared._phase_completed("benchmark", "source-index", started)

    started = shared._phase_started("benchmark", "derive-tasks")
    terra_tasks = derive_tasks(source)
    shared._phase_completed("benchmark", "derive-tasks", started)

    started = shared._phase_started("benchmark", "prepare-managed-form-oracle")
    source, task, content_paths, pristine = await prepare_form_canary_task(
        source,
        skills_root=skills_root,
        terra_tasks=terra_tasks,
        timeout_seconds=min(120.0, operation_timeout_seconds),
    )
    shared._phase_completed("benchmark", "prepare-managed-form-oracle", started)

    # The task preparation changed one Form.xml intentionally. Refresh the persistent
    # discovery index before any paid process exists so Luna sees the exact augmented oracle.
    await warm_realistic_source_search(source.root, cf_sha256)
    return source, task, content_paths, pristine


def _write_prepared_inputs(
    path: Path,
    *,
    commit: str,
    profile: str,
    cf_sha256: str,
    task: dict[str, Any],
    content_paths: tuple[str, ...],
    pristine: dict[str, str],
    extension_template: PreparedFormExtensionTemplate,
) -> None:
    target = localized._run_owned_prepared_path(path, must_exist=False)
    payload = {
        "schema_version": _PREPARED_SCHEMA_VERSION,
        "product_commit": commit,
        "source_profile": profile,
        "source_cf_sha256": cf_sha256,
        "task": task,
        "content_paths": list(content_paths),
        "pristine": pristine,
        "extension_template": {
            "source_fingerprint": extension_template.source_fingerprint,
            "binding_identity_sha256": extension_template.binding_identity_sha256,
        },
    }
    encoded = (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    if len(encoded) > _MAX_PREPARED_BYTES:
        raise RuntimeError("Luna managed-form prepared state exceeds the bounded size")
    with target.open("xb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())


def _load_prepared_inputs(
    path: Path,
    *,
    commit: str,
    profile: str,
    cf_sha256: str,
) -> tuple[
    dict[str, Any],
    tuple[str, ...],
    dict[str, str],
    PreparedFormExtensionTemplate,
]:
    target = localized._run_owned_prepared_path(path, must_exist=True)
    data = target.read_bytes()
    if not data or len(data) > _MAX_PREPARED_BYTES:
        raise RuntimeError("Luna managed-form prepared state has an invalid size")
    expected = os.environ.get(_PREPARED_SHA256_ENV, "").strip().casefold()
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
        raise RuntimeError("Luna managed-form prepared state SHA-256 binding is unavailable")
    if hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError("Luna managed-form prepared state changed after pre-model preparation")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Luna managed-form prepared state is invalid JSON") from exc
    if not isinstance(payload, dict):
        raise TypeError("Luna managed-form prepared state must be an object")
    if (
        payload.get("schema_version") != _PREPARED_SCHEMA_VERSION
        or payload.get("product_commit") != commit
        or payload.get("source_profile") != profile
        or payload.get("source_cf_sha256") != cf_sha256
    ):
        raise RuntimeError("Luna managed-form prepared identity binding does not match this run")

    task_raw = payload.get("task")
    paths_raw = payload.get("content_paths")
    pristine_raw = payload.get("pristine")
    extension_raw = payload.get("extension_template")
    if not isinstance(task_raw, dict):
        raise TypeError("Luna managed-form prepared task is invalid")
    if (
        not isinstance(paths_raw, list)
        or len(paths_raw) < 5
        or any(not isinstance(item, str) or not item for item in paths_raw)
    ):
        raise RuntimeError("Luna managed-form content paths are invalid")
    content_paths = tuple(cast(str, item) for item in paths_raw)
    if len(set(content_paths)) != len(content_paths):
        raise RuntimeError("Luna managed-form content paths contain duplicates")
    if not isinstance(pristine_raw, dict) or not pristine_raw:
        raise RuntimeError("Luna managed-form source snapshot is invalid")
    if not isinstance(extension_raw, dict) or set(extension_raw) != {
        "source_fingerprint",
        "binding_identity_sha256",
    }:
        raise RuntimeError("Luna managed-form prepared extension identity is invalid")
    extension_template = PreparedFormExtensionTemplate(
        _prepared_extension_template_root(target),
        _require_sha256(
            extension_raw.get("source_fingerprint"),
            "extension source fingerprint",
        ),
        _require_sha256(
            extension_raw.get("binding_identity_sha256"),
            "extension form binding identity",
        ),
    )
    from integrations.effective_configuration import source_tree_fingerprint

    try:
        actual_extension_fingerprint = source_tree_fingerprint(extension_template.root)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Luna managed-form prepared extension template is unavailable"
        ) from exc
    if actual_extension_fingerprint != extension_template.source_fingerprint:
        raise RuntimeError("Luna managed-form prepared extension template changed")
    if any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in pristine_raw.items()
    ):
        raise RuntimeError("Luna managed-form source snapshot contains invalid entries")
    pristine = cast(dict[str, str], pristine_raw)

    task = cast(dict[str, Any], task_raw)
    request = form_request_from_task(task)
    budget = task.get("budget")
    mutation = task.get("mutation")
    target_path = task.get("target_path")
    allowed_paths = task.get("allowed_paths")
    if (
        not isinstance(budget, dict)
        or budget.get("max_attempts") != 1
        or isinstance(budget.get("max_seconds"), bool)
        or not isinstance(budget.get("max_seconds"), (int, float))
        or float(cast(int | float, budget["max_seconds"])) != FORM_CANARY_SECONDS
    ):
        raise RuntimeError("Luna managed-form task budget is invalid")
    if (
        not isinstance(target_path, str)
        or target_path not in content_paths
        or target_path not in pristine
        or not pristine[target_path].startswith("sha256:")
    ):
        raise RuntimeError("Luna managed-form task target is invalid")
    if allowed_paths != [target_path]:
        raise RuntimeError("Luna managed-form task allowed paths are invalid")
    if (
        not isinstance(mutation, dict)
        or not isinstance(mutation.get("before"), str)
        or not mutation.get("before")
        or not isinstance(mutation.get("after"), str)
        or not mutation.get("after")
        or mutation.get("before") == mutation.get("after")
    ):
        raise RuntimeError("Luna managed-form task mutation is invalid")
    if request.control_name not in cast(str, mutation["before"]):
        raise RuntimeError("Luna managed-form oracle does not contain the requested control")
    if request.control_name in cast(str, mutation["after"]):
        raise RuntimeError("Luna managed-form seeded source already contains the requested control")
    for content_path in content_paths:
        value = pristine.get(content_path)
        if not isinstance(value, str) or not value.startswith("sha256:"):
            raise RuntimeError("Luna managed-form target snapshot is not content-bound")
    return deepcopy(task), content_paths, dict(pristine), extension_template


def _production_form_executor(orchestrator: Any) -> Any:
    pending = [orchestrator]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None:
            continue
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        executor = getattr(current, "_form_executor", None)
        if executor is not None and callable(getattr(executor, "execute", None)):
            return executor
        for attribute in ("_base", "_inner", "_extension"):
            child = getattr(current, attribute, None)
            if child is not None:
                pending.append(child)
    raise TypeError("Luna managed-form canary has no production FormExecutor")


def _production_form_tools(orchestrator: Any) -> Any:
    executor = _production_form_executor(orchestrator)
    form_tools = getattr(executor, "_form_tools", None)
    if form_tools is not None and callable(getattr(form_tools, "add_bound_input_field", None)):
        return form_tools
    raise TypeError("Luna managed-form canary has no production semantic form editor")


def _instrument_form_edit(session: Any, counters: dict[str, int]) -> None:
    form_tools = _production_form_tools(session.runner._orchestrator)
    original = form_tools.add_bound_input_field

    async def observed(*args: Any, **kwargs: Any) -> Any:
        counters["form_edit_calls"] = counters.get("form_edit_calls", 0) + 1
        result = await original(*args, **kwargs)
        if (
            bool(getattr(result, "succeeded", False))
            and getattr(result, "receipt", None) is not None
        ):
            counters["form_edit_confirmed"] = counters.get("form_edit_confirmed", 0) + 1
        return result

    form_tools.add_bound_input_field = observed


def _form_execution_passes(
    record: Any,
    *,
    form_edit_confirmed: int,
    write_text_calls: int,
    enterprise_outcomes: list[str],
) -> bool:
    return (
        form_edit_confirmed >= 1
        and write_text_calls == 0
        and int(getattr(record, "dump_operations", 0)) >= 2
        and int(getattr(record, "load_operations", 0)) >= 1
        and int(getattr(record, "designer_operations", 0)) >= 1
        and int(getattr(record, "database_update_operations", 0)) >= 1
        and int(getattr(record, "enterprise_operations", 0)) >= 1
        and int(getattr(record, "full_configuration_round_trips", 0)) == 0
        and bool(enterprise_outcomes)
        and enterprise_outcomes[-1] == "succeeded"
    )


async def _prepare_pre_model(args: argparse.Namespace) -> int:
    from integrations.local_runtime_config import load_local_runtime_config

    commit = localized._attest_product_commit(args.product_commit)
    profile, cf_sha256 = localized._trusted_source_identity()
    base = load_local_runtime_config(args.config)
    source, task, content_paths, pristine = await _derive_form_inputs(
        args.source_checkout,
        cf_sha256,
        skills_root=base.skills_root,
        operation_timeout_seconds=base.operation_timeout_seconds,
    )
    prepared_state = localized._run_owned_prepared_path(
        cast(Path, args.prepare_output),
        must_exist=False,
    )
    extension_template = await _prepare_reusable_extension_template(
        source.root,
        task,
        skills_root=base.skills_root,
        prepared_state=prepared_state,
    )
    _write_prepared_inputs(
        prepared_state,
        commit=commit,
        profile=profile,
        cf_sha256=cf_sha256,
        task=task,
        content_paths=content_paths,
        pristine=pristine,
        extension_template=extension_template,
    )
    request = form_request_from_task(task)
    print(
        "Luna managed-form pre-model preparation: "
        f"state=ready source_files={len(pristine)} task_count={len(content_paths)} "
        f"object={request.target.reference} form={request.form_name} "
        f"control={request.control_name}",
        flush=True,
    )
    # Keep source referenced so static analysis catches accidental return-shape drift.
    if source.root != args.source_checkout.resolve(strict=True):
        raise RuntimeError("Luna managed-form prepared source root changed unexpectedly")
    return 0


async def _run(args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True

    from agent.change_policy import ChangeMode
    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import ConfigurationCheckProfile
    from tests.golden.live_runner import _require_product_platform
    from tests.golden.paid_budget import PaidBudgetLedger, PaidModelBudget
    from tests.golden.protection import snapshot_protected_repository
    from tests.realistic import shared_source_runner as shared
    from tests.realistic.private_tasks import compare_snapshot, prepare_source

    commit = localized._attest_product_commit(args.product_commit)
    profile, cf_sha256 = localized._trusted_source_identity()
    base = load_local_runtime_config(args.config)
    _require_product_platform(base, "8.3.27")

    prepared_extension: PreparedFormExtensionTemplate | None = None
    if args.prepared_input is None:
        source, task, content_paths, pristine = await _derive_form_inputs(
            args.source_checkout,
            cf_sha256,
            skills_root=base.skills_root,
            operation_timeout_seconds=base.operation_timeout_seconds,
        )
    else:
        started = shared._phase_started("benchmark", "source-index")
        source = prepare_source(args.source_checkout)
        shared._phase_completed("benchmark", "source-index", started)
        task, content_paths, pristine, prepared_extension = _load_prepared_inputs(
            args.prepared_input,
            commit=commit,
            profile=profile,
            cf_sha256=cf_sha256,
        )
        if not compare_snapshot(pristine, source.root).exact:
            raise RuntimeError("Luna managed-form source changed after pre-model preparation")
        print("Luna managed-form pre-model preparation: state=reused", flush=True)

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    if prepared_extension is None:
        extension_template = _prepare_task_extension_template(
            source.root,
            base.skills_root,
            output,
        )
    else:
        _attest_prepared_extension_for_task(source.root, task, prepared_extension)
        extension_template = prepared_extension.root
    config = replace(
        base,
        workspace_root=source.root,
        task_root=output / "runtime-root",
        provider="openai",
        model=localized.CANARY_MODEL,
        api_key_env="OPENAI_API_KEY",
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
        extension_name=_FORM_EXTENSION_NAME,
    )
    protected = (
        snapshot_protected_repository(),
        snapshot_protected_repository(
            paths=(
                "agent/",
                "tools/",
                "integrations/",
                "tests/realistic/",
                "scripts/run-realistic-benchmark.py",
                "scripts/run_realistic_luna_canary.py",
                "scripts/run_realistic_form_canary.py",
            )
        ),
    )
    ledger = PaidBudgetLedger(
        PaidModelBudget(
            FORM_CANARY_MAX_MODEL_TURNS,
            FORM_CANARY_MAX_INPUT_TOKENS,
            FORM_CANARY_MAX_OUTPUT_TOKENS,
            localized.CANARY_INPUT_ALLOWANCE_PER_CALL,
            localized.CANARY_OUTPUT_ALLOWANCE_PER_CALL,
        )
    )
    provider_counters: dict[str, int] = {}
    discovery_counters: dict[str, int] = {}
    mutation_counters: dict[str, int] = {}
    form_counters: dict[str, int] = {}
    enterprise_outcomes: list[str] = []
    original_instrument = shared._instrument_runtime

    def instrument(session: Any, task_id: str) -> None:
        localized._instrument_canary_runtime(
            session,
            task_id,
            provider_counters=provider_counters,
            discovery_counters=discovery_counters,
            mutation_counters=mutation_counters,
            enterprise_outcomes=enterprise_outcomes,
            base_instrument=original_instrument,
        )
        _instrument_form_edit(session, form_counters)

    shared._instrument_runtime = instrument
    try:
        record, cleaned = await shared._run_task(
            task,
            config,
            source,
            args.baseline_infobase.resolve(strict=True),
            pristine,
            content_paths,
            output,
            ledger,
            protected,
            change_mode=ChangeMode.EXTENSION_FIRST,
        )
    finally:
        shared._instrument_runtime = original_instrument

    source_clean = compare_snapshot(pristine, source.root).exact
    dispatched = ledger.dispatched_calls
    confirmed = provider_counters.get("confirmed", 0)
    searches = discovery_counters.get("search_code", 0)
    write_text_calls = mutation_counters.get("write_text_calls", 0)
    write_text_confirmed = mutation_counters.get("write_text_confirmed", 0)
    form_edit_calls = form_counters.get("form_edit_calls", 0)
    form_edit_confirmed = form_counters.get("form_edit_confirmed", 0)
    enterprise_outcome = ",".join(enterprise_outcomes) if enterprise_outcomes else "not-observed"
    base_record = record.base
    print(
        "Luna managed-form canary result: "
        f"terminal={base_record.terminal_state} verified={str(base_record.verified_pass).lower()} "
        f"search_code_calls={searches} model_calls={dispatched} provider_confirmed={confirmed} "
        f"form_edit_calls={form_edit_calls} form_edit_confirmed={form_edit_confirmed} "
        f"write_text_calls={write_text_calls} write_text_confirmed={write_text_confirmed} "
        f"dumps={base_record.dump_operations} loads={base_record.load_operations} "
        f"checks={base_record.designer_operations} updates={base_record.database_update_operations} "
        f"enterprise={base_record.enterprise_operations} enterprise_outcome={enterprise_outcome} "
        f"cleanup={str(cleaned).lower()} source_clean={str(source_clean).lower()} "
        f"wall_seconds={base_record.wall_seconds:.3f}",
        flush=True,
    )
    if not base_record.verified_pass:
        localized._print_failure_diagnostics(
            base_record,
            enterprise_outcomes=enterprise_outcomes,
        )

    succeeded = (
        base_record.verified_pass
        and 1 <= dispatched <= FORM_CANARY_MAX_MODEL_TURNS
        and confirmed == dispatched
        and ledger.prevented_calls == 0
        and _form_execution_passes(
            base_record,
            form_edit_confirmed=form_edit_confirmed,
            write_text_calls=write_text_calls,
            enterprise_outcomes=enterprise_outcomes,
        )
        and cleaned
        and source_clean
        and commit == args.product_commit.strip().casefold()
    )
    return 0 if succeeded else 1


def main() -> int:
    args = _parser().parse_args()
    if args.prepare_output is not None:
        return asyncio.run(_prepare_pre_model(args))
    relocation = localized._relocate_trusted_policy_checkout()
    try:
        return asyncio.run(_run(args))
    finally:
        localized._restore_trusted_policy_checkout(relocation)


if __name__ == "__main__":
    raise SystemExit(main())
