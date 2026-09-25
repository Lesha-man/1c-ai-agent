from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from scripts.run_realistic_luna_canary import _attest_product_commit, _select_catalog
from tests.golden.benchmark.provenance import diagnose_product_checkout

ROOT = Path(__file__).resolve().parents[1]
_PROBE_API_KEY_ENV = "ONEC_NATIVE_DUMP_PROBE_API_KEY"
_PRIVATE_CF_PATH_ENV = "PRIVATE_CF_PATH"
_PROBE_TIMEOUT_SECONDS = 360.0
_SOURCE_SEARCH_PREBUILD_TIMEOUT_SECONDS = 1200.0
_CURRENT_STAGE = "startup"
_SAFE_NATIVE_STEPS = frozenset(
    {
        "fix_configuration_ext_incomplete",
        "fix_forms_incomplete",
        "refuse_dev_merge",
        "require_storage_for_work",
    }
)
_NATIVE_CODE_STEPS = {
    "mcp.native.forms-incomplete": "fix_forms_incomplete",
    "mcp.native.configuration-ext-incomplete": "fix_configuration_ext_incomplete",
    "mcp.native.storage-required": "require_storage_for_work",
    "mcp.native.refuse-dev-merge": "refuse_dev_merge",
}
_SAFE_MCP_CODES = frozenset(
    {
        "mcp.startup",
        "mcp.protocol",
        "mcp.timeout",
        "mcp.cancelled",
        "mcp.crash",
        "mcp.missing-tool",
        "mcp.closed",
        "mcp.native.forms-incomplete",
        "mcp.native.configuration-ext-incomplete",
        "mcp.native.storage-required",
        "mcp.native.refuse-dev-merge",
        "mcp.native.storage-access-error",
        "mcp.native.storage-error",
        "mcp.native.storage-offline",
        "mcp.native.operation-failed",
        "mcp.native.exception-file-not-found",
        "mcp.native.exception-permission",
        "mcp.native.exception-timeout",
        "mcp.native.exception-unicode",
        "mcp.native.exception-os",
        "mcp.native.exception-value",
    }
)
_STEP = re.compile(r"(?:^|[;| ])step=([A-Za-z0-9_-]{1,64})(?:$|[;| ])")
_PROCESS_EXIT = re.compile(r"(?:^|\s)exit_code=(-?[0-9]+|none)(?:\s|$)")
_PROTOCOL_SIGNATURES = (
    ("successful dump_objects returned no source files", "no_source_files"),
    ("dump_objects response must contain dumpedPaths array", "missing_dumped_paths"),
    ("dumped path must be a string", "invalid_dumped_path"),
    ("dumped path escapes the configured workspace", "dumped_path_escape"),
    ("native MCP response must contain boolean ok", "missing_ok"),
)
_METADATA_FAILURE_SIGNATURES = (
    ("metadata source is not valid xml", "invalid_xml"),
    ("metadata source does not contain", "object_type_missing"),
    ("does not match", "object_name_mismatch"),
    ("metadata attribute already exists", "duplicate_attribute"),
    ("cannot read metadata source before edit", "source_read_failed"),
    ("script cannot be re-attested", "script_reattest_failed"),
    ("script file identity changed", "script_identity_changed"),
    ("script bytes no longer match", "script_digest_changed"),
    ("structural validation failed", "editor_structural_validation"),
    ("reported success without a material source change", "no_material_change"),
    ("did not produce exactly one requested", "requested_attribute_missing"),
    ("different semantic type", "semantic_type_mismatch"),
    ("changed existing metadata outside", "unexpected_structural_delta"),
)
_ENTERPRISE_FAILURE_SIGNATURES = (
    ("api-ms-win-core-apiquery-l2-1-0.dll", "windows-apiquery-dll"),
    ("status_dll_not_found", "windows-dll-status"),
    ("0xc0000135", "windows-dll-status"),
    ("err_module_not_found", "node-module-not-found"),
    ("cannot find package", "node-package-not-found"),
    ("cannot find module", "node-module-not-found"),
    ("spawn enoent", "spawn-enoent"),
    ("spawn eacces", "spawn-eacces"),
    ("spawn eperm", "spawn-eperm"),
    ("spawn einval", "spawn-einval"),
    ("spawn unknown", "spawn-unknown"),
    ("targetclosederror", "browser-closed"),
    ("target page, context or browser has been closed", "browser-closed"),
    ("browser has been closed", "browser-closed"),
    ("host system is missing dependencies", "host-dependencies"),
    ("executable doesn't exist", "browser-executable"),
    ("browser executable", "browser-executable"),
    ("failed to launch", "browser-launch"),
    ("browsertype.launchpersistentcontext", "browser-launch-persistent"),
    ("browsertype.launch", "browser-launch"),
    ("protocol error", "browser-protocol"),
)


@dataclass(frozen=True, slots=True)
class SafeDumpClassification:
    mcp_code: str
    native_step: str
    adapter_protocol: str
    missing_forms: bool
    missing_ext: bool
    objects_to_get: bool
    objects_to_capture: bool


@dataclass(frozen=True, slots=True)
class SafeMetadataClassification:
    failure_signature: str
    diagnostic_present: bool
    support_guard: bool
    validation_output: bool


@dataclass(frozen=True, slots=True)
class SafeEnterpriseClassification:
    failure_signature: str
    diagnostic_present: bool
    process_status_present: bool
    process_exit_code: str
    stderr_present: bool


def _mark_stage(stage: str) -> None:
    global _CURRENT_STAGE
    _CURRENT_STAGE = stage
    print(f"Luna native dump probe phase={stage} state=started", flush=True)


def _safe_disposable_failure_signature(exc: BaseException) -> str:
    message = " ".join(str(exc).split()).casefold()
    signatures = (
        ("baseline clone requires a fresh disposable run root", "clone-run-root-not-fresh"),
        ("disposable run-root parent is unavailable", "clone-run-root-parent-unavailable"),
        ("trusted baseline infobase is unavailable", "clone-baseline-unavailable"),
        ("trusted baseline infobase must be a real directory", "clone-baseline-unsafe"),
        ("trusted baseline infobase overlaps mutable task state", "clone-baseline-overlap"),
        ("trusted baseline 1cv8.1cd is unavailable", "clone-baseline-db-unavailable"),
        ("trusted baseline 1cv8.1cd must be a real file", "clone-baseline-db-unsafe"),
        ("baseline clone did not materialize 1cv8.1cd", "clone-db-not-materialized"),
        (
            "fresh disposable 1c baseline failed authoritative checkconfig",
            "clone-baseline-check-failed",
        ),
        ("pre-existing extension", "clone-preexisting-extension"),
        ("1c bootstrap phase", "clone-bootstrap-failed"),
    )
    for fragment, signature in signatures:
        if fragment in message:
            return signature
    return "unclassified"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Probe production dump, metadata authoring, and Enterprise startup before paid model use."
        )
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--baseline-infobase", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--product-commit", required=True)
    return parser


def _private_cf_revision() -> str:
    raw = os.environ.get(_PRIVATE_CF_PATH_ENV, "").strip()
    if not raw:
        raise RuntimeError("native dump source-search prebuild requires the trusted CF path")
    requested = Path(raw)
    if requested.is_symlink():
        raise RuntimeError("trusted CF path must not be a symlink")
    try:
        cf_path = requested.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError("trusted CF path cannot be resolved") from exc
    if not cf_path.is_file() or cf_path.is_symlink():
        raise RuntimeError("trusted CF path must be a real file")

    digest = hashlib.sha256()
    try:
        with cf_path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    except OSError as exc:
        raise RuntimeError("trusted CF cannot be hashed for source-search prebuild") from exc
    return digest.hexdigest()


def _safe_dump_classification(result: Any) -> SafeDumpClassification:
    texts: list[str] = []
    mcp_code = "none"
    for diagnostic in getattr(result, "diagnostics", ()):
        code = getattr(diagnostic, "code", None)
        if isinstance(code, str) and code in _SAFE_MCP_CODES and mcp_code == "none":
            mcp_code = code
        for value in (
            getattr(diagnostic, "message", None),
            getattr(diagnostic, "raw_excerpt", None),
        ):
            if isinstance(value, str):
                texts.append(value)
    failure = getattr(result, "failure", None)
    failure_message = getattr(failure, "message", None)
    if isinstance(failure_message, str):
        texts.append(failure_message)

    joined = " | ".join(texts)
    native_step = _NATIVE_CODE_STEPS.get(mcp_code, "none")
    if native_step == "none":
        for match in _STEP.finditer(joined):
            candidate = match.group(1)
            native_step = candidate if candidate in _SAFE_NATIVE_STEPS else "other"
            break

    adapter_protocol = "none"
    if mcp_code == "mcp.protocol":
        for signature, label in _PROTOCOL_SIGNATURES:
            if signature in joined:
                adapter_protocol = label
                break

    return SafeDumpClassification(
        mcp_code=mcp_code,
        native_step=native_step,
        adapter_protocol=adapter_protocol,
        missing_forms="missingForms=" in joined,
        missing_ext="missingExt=" in joined,
        objects_to_get="objectsToGet=" in joined,
        objects_to_capture="objectsToCapture=" in joined,
    )


def _safe_metadata_classification(result: Any) -> SafeMetadataClassification:
    texts: list[str] = []
    failure = getattr(result, "failure", None)
    message = getattr(failure, "message", None)
    if isinstance(message, str):
        texts.append(message)
    diagnostics = getattr(result, "diagnostics", ())
    for diagnostic in diagnostics:
        for value in (
            getattr(diagnostic, "message", None),
            getattr(diagnostic, "raw_excerpt", None),
        ):
            if isinstance(value, str):
                texts.append(value)
    joined = " | ".join(texts).casefold()
    signature = "other"
    for needle, label in _METADATA_FAILURE_SIGNATURES:
        if needle in joined:
            signature = label
            break
    return SafeMetadataClassification(
        failure_signature=signature,
        diagnostic_present=bool(diagnostics),
        support_guard=("поддерж" in joined or "замок" in joined or "support" in joined),
        validation_output=("validation" in joined or "проверк" in joined),
    )


def _safe_enterprise_classification(result: Any) -> SafeEnterpriseClassification:
    texts: list[str] = []
    diagnostics = getattr(result, "diagnostics", ())
    process_status_present = False
    process_exit_code = "unavailable"
    stderr_present = False
    for diagnostic in diagnostics:
        code = getattr(diagnostic, "code", None)
        message = getattr(diagnostic, "message", None)
        raw_excerpt = getattr(diagnostic, "raw_excerpt", None)
        if code == "enterprise.process-status" and isinstance(message, str):
            process_status_present = True
            exit_match = _PROCESS_EXIT.search(message)
            if exit_match is not None:
                process_exit_code = exit_match.group(1)
            stderr_present = "stderr_present=true" in message.casefold()
        for value in (message, raw_excerpt):
            if isinstance(value, str):
                texts.append(value)
    failure = getattr(result, "failure", None)
    message = getattr(failure, "message", None)
    if isinstance(message, str):
        texts.append(message)
    joined = " | ".join(texts).casefold()
    signature = "none"
    for needle, label in _ENTERPRISE_FAILURE_SIGNATURES:
        if needle in joined:
            signature = label
            break
    if signature == "none" and joined:
        signature = "other-" + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]
    return SafeEnterpriseClassification(
        failure_signature=signature,
        diagnostic_present=bool(diagnostics),
        process_status_present=process_status_present,
        process_exit_code=process_exit_code,
        stderr_present=stderr_present,
    )


async def _run(args: argparse.Namespace) -> int:
    from agent.change_policy import ChangeMode
    from integrations.local_runtime import create_new_local_session
    from integrations.local_runtime_config import load_local_runtime_config
    from integrations.onec_cli import ConfigurationCheckProfile
    from tests.realistic.private_tasks import prepare_source
    from tests.realistic.source_search_warmup import warm_realistic_source_search
    from tools.acceptance_scenarios import CODE_ONLY_SMOKE_SCENARIO_ID
    from tools.metadata import (
        AddAttributeRequest,
        MetadataAttributeDefinition,
        MetadataAttributeType,
    )
    from tools.onec import (
        ConfigurationTarget,
        OperationControls,
        OperationScope,
        ResourceRef,
    )

    _mark_stage("attest")
    provenance = diagnose_product_checkout(ROOT, expected_commit=args.product_commit)
    print(
        "Luna native dump probe provenance: "
        f"root_available={str(provenance.root_available).lower()} "
        f"head_command_ok={str(provenance.head_command_ok).lower()} "
        f"head_valid={str(provenance.head_valid).lower()} "
        f"expected_head_matches={str(provenance.expected_head_matches).lower()} "
        f"status_command_ok={str(provenance.status_command_ok).lower()} "
        f"dirty_entries={provenance.dirty_entries} "
        f"ignored_command_ok={str(provenance.ignored_command_ok).lower()} "
        f"ignored_importable_entries={provenance.ignored_importable_entries}",
        flush=True,
    )
    _attest_product_commit(args.product_commit)
    _mark_stage("prepare-source")
    source = prepare_source(args.source_checkout)
    _mark_stage("select-catalog")
    catalog_name, _ = _select_catalog(source)

    _mark_stage("prepare-output")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    task_root = output / "tasks"
    task_root.mkdir()

    _mark_stage("load-config")
    base = load_local_runtime_config(args.config)
    config = replace(
        base,
        workspace_root=source.root,
        task_root=task_root,
        provider="openai",
        model="gpt-5.6-luna",
        api_key_env=_PROBE_API_KEY_ENV,
        reasoning_effort="low",
        model_profiles=(),
        source_origin="private-profile:owner-real-cf",
        source_revision=_private_cf_revision(),
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
        max_attempts=1,
        model_timeout_seconds=min(base.model_timeout_seconds, 90.0),
        operation_timeout_seconds=_PROBE_TIMEOUT_SECONDS,
        max_cycles=1,
        change_mode=ChangeMode.DIRECT,
        allow_direct_fallback=False,
    )

    previous_key = os.environ.get(_PROBE_API_KEY_ENV)
    os.environ[_PROBE_API_KEY_ENV] = "unused-native-dump-probe-key"
    session = None
    result = None
    metadata_result = None
    enterprise_result = None
    close_error: str | None = None
    rollback_error: str | None = None
    cleanup_error: str | None = None
    bootstrap_cache_error: str | None = None
    try:
        _mark_stage("create-session")
        session = create_new_local_session(
            config,
            task_id="realistic-native-dump-probe",
            goal=(
                "Native dump, metadata authoring, and Enterprise startup diagnostic only; "
                "no model invocation is allowed."
            ),
            now="2026-09-01T00:00:00Z",
        )
        controls = OperationControls(timeout_seconds=_PROBE_TIMEOUT_SECONDS)
        _mark_stage("clone-test")
        created = await session.environment.clone_from_baseline(args.baseline_infobase, controls)
        if not created:
            raise RuntimeError("native dump probe could not create a fresh disposable TEST")

        tools = cast(Any, session.recovery)._tools
        target = ConfigurationTarget("Catalog", catalog_name)
        scope = OperationScope.partial((ResourceRef.from_target(target),))
        _mark_stage("dump-objects")
        result = await tools.dump_objects((target,), scope, controls)
        if result.succeeded:
            _mark_stage("metadata-authoring")
            orchestrator = cast(Any, session.runner)._orchestrator._inner
            metadata_executor = orchestrator._metadata_executor
            if metadata_executor is None:
                raise RuntimeError("production runtime has no metadata executor")
            metadata = metadata_executor._delegate._metadata_tools
            metadata_result = await metadata.add_attribute(
                AddAttributeRequest(
                    target,
                    MetadataAttributeDefinition(
                        "BenchmarkCanary",
                        MetadataAttributeType.string(20),
                    ),
                ),
                controls,
            )
        if metadata_result is not None and metadata_result.succeeded:
            enterprise = session.enterprise
            if enterprise is None:
                raise RuntimeError("production runtime has no Enterprise acceptance adapter")
            _mark_stage("enterprise-runtime-preparation")
            prepared = await enterprise.prepare_runtime(controls)
            if prepared is not None:
                print(
                    f"Luna Enterprise pre-model preparation: outcome={prepared.outcome.value}",
                    flush=True,
                )
                raise RuntimeError("Enterprise runtime preparation failed before paid model use")
            _mark_stage("enterprise-web-client")
            enterprise_result = await enterprise.run_test(CODE_ONLY_SMOKE_SCENARIO_ID, controls)
    finally:
        if session is not None:
            print("Luna native dump probe phase=cleanup state=started", flush=True)
            try:
                await asyncio.to_thread(session.workspace.rollback_task)
            except Exception as exc:  # noqa: BLE001
                rollback_error = type(exc).__name__
            try:
                await session.close()
            except Exception as exc:  # noqa: BLE001
                close_error = type(exc).__name__
            if (
                close_error is None
                and enterprise_result is not None
                and enterprise_result.succeeded
            ):
                try:
                    from tests.realistic import shared_source_runner as shared

                    exported = shared._export_luna_enterprise_bootstrap(
                        session.environment.settings.run_root
                    )
                    if not exported:
                        raise RuntimeError("completed Enterprise probe had no reusable bootstrap")
                    print(
                        "Luna Enterprise bootstrap cache: state=exported-before-paid-model",
                        flush=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    bootstrap_cache_error = type(exc).__name__
            try:
                if session.environment.settings.run_root.exists():
                    session.environment.cleanup()
            except Exception as exc:  # noqa: BLE001
                cleanup_error = type(exc).__name__
        if previous_key is None:
            os.environ.pop(_PROBE_API_KEY_ENV, None)
        else:
            os.environ[_PROBE_API_KEY_ENV] = previous_key

    if result is None:
        raise RuntimeError("native dump probe did not produce an operation result")

    classification = _safe_dump_classification(result)
    failure = result.failure
    failure_kind = "none" if failure is None else failure.kind.value
    mutation_state = "none" if failure is None else failure.mutation_state.value
    retryability = "none" if failure is None else failure.retryability.value
    source_files = len(result.value) if result.succeeded and result.value is not None else 0
    print(
        "Luna native dump probe: "
        f"status={result.status.value} failure={failure_kind} "
        f"mutation_state={mutation_state} retryability={retryability} "
        f"mcp_code={classification.mcp_code} native_step={classification.native_step} "
        f"adapter_protocol={classification.adapter_protocol} "
        f"missing_forms={str(classification.missing_forms).lower()} "
        f"missing_ext={str(classification.missing_ext).lower()} "
        f"objects_to_get={str(classification.objects_to_get).lower()} "
        f"objects_to_capture={str(classification.objects_to_capture).lower()} "
        f"source_files={source_files} duration_seconds={result.duration_seconds:.3f}",
        flush=True,
    )
    if metadata_result is not None:
        metadata_classification = _safe_metadata_classification(metadata_result)
        metadata_failure = metadata_result.failure
        metadata_kind = "none" if metadata_failure is None else metadata_failure.kind.value
        metadata_mutation = (
            "none" if metadata_failure is None else metadata_failure.mutation_state.value
        )
        metadata_retryability = (
            "none" if metadata_failure is None else metadata_failure.retryability.value
        )
        print(
            "Luna metadata authoring probe: "
            f"status={metadata_result.status.value} failure={metadata_kind} "
            f"mutation_state={metadata_mutation} retryability={metadata_retryability} "
            f"failure_signature={metadata_classification.failure_signature} "
            f"diagnostic_present={str(metadata_classification.diagnostic_present).lower()} "
            f"support_guard={str(metadata_classification.support_guard).lower()} "
            f"validation_output={str(metadata_classification.validation_output).lower()} "
            f"duration_seconds={metadata_result.duration_seconds:.3f}",
            flush=True,
        )
    if enterprise_result is not None:
        enterprise_classification = _safe_enterprise_classification(enterprise_result)
        enterprise_failure = enterprise_result.failure
        enterprise_kind = "none" if enterprise_failure is None else enterprise_failure.kind.value
        print(
            "Luna Enterprise pre-model probe: "
            f"status={enterprise_result.status.value} failure={enterprise_kind} "
            f"failure_signature={enterprise_classification.failure_signature} "
            f"diagnostic_present={str(enterprise_classification.diagnostic_present).lower()} "
            f"process_status_present={str(enterprise_classification.process_status_present).lower()} "
            f"process_exit_code={enterprise_classification.process_exit_code} "
            f"stderr_present={str(enterprise_classification.stderr_present).lower()} "
            f"duration_seconds={enterprise_result.duration_seconds:.3f}",
            flush=True,
        )
    for label, value in (
        ("close_error", close_error),
        ("rollback_error", rollback_error),
        ("cleanup_error", cleanup_error),
        ("bootstrap_cache_error", bootstrap_cache_error),
    ):
        if value is not None:
            print(f"Luna native dump probe {label}={value}", flush=True)

    ready = (
        result.succeeded
        and metadata_result is not None
        and metadata_result.succeeded
        and enterprise_result is not None
        and enterprise_result.succeeded
        and close_error is None
        and rollback_error is None
        and cleanup_error is None
        and bootstrap_cache_error is None
    )
    if ready:
        _mark_stage("source-search-prebuild")
        await warm_realistic_source_search(
            source.root,
            _private_cf_revision(),
            timeout_seconds=_SOURCE_SEARCH_PREBUILD_TIMEOUT_SECONDS,
        )
    print(
        f"Luna metadata authoring probe: pre_provider_ready={str(ready).lower()}",
        flush=True,
    )
    return 0 if ready else 1


def main() -> int:
    try:
        return asyncio.run(_run(_parser().parse_args()))
    except Exception as exc:  # noqa: BLE001
        print(
            "Luna native dump probe error: "
            f"class={type(exc).__name__} stage={_CURRENT_STAGE} "
            f"failure_signature={_safe_disposable_failure_signature(exc)}",
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
