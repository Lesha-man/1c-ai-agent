from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from xml.etree import ElementTree

from integrations.local_runtime import LocalRuntimeSession
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)

from .private_tasks import RealisticTaskPackError, snapshot_tree

TEST_ORACLE_MISMATCH_REASON = "independent TEST object differs from private oracle"
TEST_EXTENSION_ORACLE_MISMATCH_REASON = (
    "independent TEST extension object differs from private oracle"
)
_CHILD_METADATA_KINDS = {
    "Forms": "Form",
    "Commands": "Command",
    "Templates": "Template",
}


async def verify_task_extension_infobase(
    config: LocalRuntimeConfig,
    session: LocalRuntimeSession,
    verifier_root: Path,
    pristine: Mapping[str, str],
    target_path: str,
    target: ConfigurationTarget,
) -> tuple[bool, str | None]:
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        return False, reason or "1C unavailable"
    if not session.environment.infobase_path.exists():
        return False, "task TEST infobase is unavailable"

    dump_root = verifier_root / "extension-dump"
    dump_root.mkdir()
    adapter = OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase_path=session.environment.infobase_path,
            source_root=dump_root,
            extension_name=config.mutation_extension_name,
            evidence_root=verifier_root / "extension-cli",
            executable=executable,
            disposable_test_infobase=True,
        )
    )
    controls = config.runtime_controls.operation
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    print(
        "Realistic independent extension verifier: phase=dump-object state=started",
        flush=True,
    )
    dumped = await adapter.dump_objects((target,), scope, controls)
    print(
        "Realistic independent extension verifier: phase=dump-object state=completed "
        f"status={dumped.status.value}",
        flush=True,
    )
    if dumped.status is not OperationStatus.SUCCEEDED:
        return False, "independent TEST extension object dump failed"

    expected_scope = verification_projection(pristine, target_path)
    actual_scope = _snapshot_verification_projection(
        dump_root,
        expected_scope,
        target_path,
    )
    hashed_paths = tuple(
        path for path, value in expected_scope.items() if value.startswith("sha256:")
    )
    hashed_present = sum(
        path in actual_scope and actual_scope[path].startswith("sha256:")
        for path in hashed_paths
    )
    shape_matched = set(expected_scope) == set(actual_scope)
    matched = expected_scope == actual_scope
    print(
        "Realistic independent extension verifier: phase=oracle-compare state=completed "
        f"expected_files={len(expected_scope)} actual_files={len(actual_scope)} "
        f"hashed_expected={len(hashed_paths)} hashed_present={hashed_present} "
        f"shape_matched={str(shape_matched).lower()} matched={str(matched).lower()}",
        flush=True,
    )
    if not matched:
        return False, TEST_EXTENSION_ORACLE_MISMATCH_REASON
    return True, None


async def verify_task_infobase(
    config: LocalRuntimeConfig,
    session: LocalRuntimeSession,
    verifier_root: Path,
    pristine: Mapping[str, str],
    target_path: str,
    target: ConfigurationTarget,
) -> tuple[bool, str | None]:
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        return False, reason or "1C unavailable"
    if not session.environment.infobase_path.exists():
        return False, "task TEST infobase is unavailable"

    dump_root = verifier_root / "dump"
    dump_root.mkdir()
    mcp = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=config.mcp_root,
            python_executable=config.python_executable,
            source_root=dump_root,
            workspace_root=dump_root,
            evidence_root=verifier_root / "mcp",
            onec_executable=executable,
            disposable_test_infobase=session.environment.infobase_path,
        )
    )
    controls = config.runtime_controls.operation
    dump_target = _verification_dump_target(target_path, target)
    scope = OperationScope.partial((ResourceRef.from_target(dump_target),))
    scope_kind = "child" if dump_target.child_path else "top-level"
    phase = "capability-probe"
    failed = False
    try:
        print(
            "Realistic independent verifier: phase=capability-probe state=started",
            flush=True,
        )
        manifest = await mcp.probe_capabilities(controls)
        capability = manifest.get(CapabilityName.DUMP_OBJECTS)
        available = capability is not None and capability.available
        print(
            "Realistic independent verifier: phase=capability-probe state=completed "
            f"available={str(available).lower()}",
            flush=True,
        )
        if not available:
            return False, "independent TEST object dump is unavailable"

        phase = "dump-object"
        print(
            f"Realistic independent verifier: phase=dump-object state=started scope={scope_kind}",
            flush=True,
        )
        dumped = await mcp.dump_objects((dump_target,), scope, controls)
        print(
            "Realistic independent verifier: phase=dump-object state=completed "
            f"scope={scope_kind} status={dumped.status.value}",
            flush=True,
        )
        if dumped.status is not OperationStatus.SUCCEEDED:
            return False, "independent TEST object dump failed"

        phase = "oracle-compare"
        expected_scope = verification_projection(pristine, target_path)
        actual_scope = _snapshot_verification_projection(
            dump_root,
            expected_scope,
            target_path,
        )
        hashed_paths = tuple(
            path for path, value in expected_scope.items() if value.startswith("sha256:")
        )
        hashed_present = sum(
            path in actual_scope and actual_scope[path].startswith("sha256:")
            for path in hashed_paths
        )
        shape_matched = set(expected_scope) == set(actual_scope)
        matched = expected_scope == actual_scope
        print(
            "Realistic independent verifier: phase=oracle-compare state=completed "
            f"scope={scope_kind} expected_files={len(expected_scope)} "
            f"actual_files={len(actual_scope)} hashed_expected={len(hashed_paths)} "
            f"hashed_present={hashed_present} shape_matched={str(shape_matched).lower()} "
            f"matched={str(matched).lower()}",
            flush=True,
        )
        if not matched:
            return False, TEST_ORACLE_MISMATCH_REASON
        return True, None
    except Exception as exc:
        failed = True
        print(
            f"Realistic independent verifier error: phase={phase} class={type(exc).__name__}",
            flush=True,
        )
        raise
    finally:
        try:
            await mcp.close()
        except Exception as exc:
            print(
                f"Realistic independent verifier error: phase=close class={type(exc).__name__}",
                flush=True,
            )
            if not failed:
                raise


def _verification_dump_target(
    target_path: str,
    target: ConfigurationTarget,
) -> ConfigurationTarget:
    normalized = SourcePath(target_path).value
    directory, name = _object_identity(normalized)
    if target.child_path or target.name != name:
        raise RealisticTaskPackError("verification target does not match task source identity")
    parts = normalized.split("/")
    if len(parts) < 4:
        return target
    child_kind = _CHILD_METADATA_KINDS.get(parts[2])
    if child_kind is None:
        return target
    child_name = parts[3].removesuffix(".xml")
    if not child_name or "." in child_name:
        raise RealisticTaskPackError("verification child metadata identity is invalid")
    del directory
    return ConfigurationTarget(target.object_type, target.name, (child_kind, child_name))


def _snapshot_verification_projection(
    root: Path,
    expected_scope: Mapping[str, str],
    target_path: str,
) -> dict[str, str]:
    shape = snapshot_tree(root)
    shape_projection = _verification_projection_or_empty(shape, target_path)
    hashed_present = tuple(
        path
        for path, value in expected_scope.items()
        if value.startswith("sha256:") and path in shape_projection
    )
    if not hashed_present:
        return shape_projection
    snapshot = snapshot_tree(root, content_paths=hashed_present)
    return _verification_projection_or_empty(snapshot, target_path)


def configuration_target(source_root: Path, target_path: str) -> ConfigurationTarget:
    directory, name = _object_identity(target_path)
    metadata_path = source_root / directory / f"{name}.xml"
    if not metadata_path.is_file() or metadata_path.is_symlink():
        raise RealisticTaskPackError(
            f"task target is not inside a top-level metadata object: {target_path}"
        )
    try:
        root = ElementTree.parse(metadata_path).getroot()
    except (OSError, ElementTree.ParseError) as exc:
        raise RealisticTaskPackError("task metadata root is unreadable") from exc
    if _local_name(root.tag) != "MetaDataObject" or len(root) != 1:
        raise RealisticTaskPackError("task metadata root has unexpected structure")
    metadata = root[0]
    object_type = _local_name(metadata.tag)
    properties = next(
        (child for child in metadata if _local_name(child.tag) == "Properties"),
        None,
    )
    declared_name = None
    if properties is not None:
        name_node = next(
            (child for child in properties if _local_name(child.tag) == "Name"),
            None,
        )
        if name_node is not None and name_node.text is not None:
            declared_name = name_node.text.strip()
    if not object_type or declared_name != name:
        raise RealisticTaskPackError("task metadata identity does not match its source path")
    return ConfigurationTarget(object_type, name)


def verification_projection_matches(
    expected: Mapping[str, str],
    actual: Mapping[str, str],
    target_path: str,
) -> bool:
    try:
        return verification_projection(expected, target_path) == verification_projection(
            actual,
            target_path,
        )
    except RealisticTaskPackError:
        return False


def verification_projection(
    snapshot: Mapping[str, str],
    target_path: str,
) -> dict[str, str]:
    normalized = SourcePath(target_path).value
    result = _verification_projection_or_empty(snapshot, normalized)
    if normalized not in result:
        raise RealisticTaskPackError("verification target is absent from source snapshot")
    return result


def _verification_projection_or_empty(
    snapshot: Mapping[str, str],
    target_path: str,
) -> dict[str, str]:
    normalized = SourcePath(target_path).value
    directory, name = _object_identity(normalized)
    metadata_path = f"{directory}/{name}.xml"
    if normalized == metadata_path:
        return {metadata_path: snapshot[metadata_path]} if metadata_path in snapshot else {}

    parts = normalized.split("/")
    if len(parts) >= 4 and parts[2] in _CHILD_METADATA_KINDS:
        child_name = parts[3].removesuffix(".xml")
        child_root = f"{directory}/{name}/{parts[2]}/{child_name}"
        child_metadata = child_root + ".xml"
        child_subtree = child_root + "/"
        return {
            path: digest
            for path, digest in snapshot.items()
            if path == child_metadata or path.startswith(child_subtree)
        }

    relevant = {metadata_path, normalized}
    return {path: digest for path, digest in snapshot.items() if path in relevant}


def object_projection_matches(
    expected: Mapping[str, str],
    actual: Mapping[str, str],
    target_path: str,
) -> bool:
    try:
        return object_projection(expected, target_path) == object_projection(actual, target_path)
    except RealisticTaskPackError:
        return False


def object_projection(snapshot: Mapping[str, str], target_path: str) -> dict[str, str]:
    result = _object_projection_or_empty(snapshot, target_path)
    if not result:
        directory, name = _object_identity(target_path)
        raise RealisticTaskPackError(
            f"metadata object is absent from source snapshot: {directory}/{name}"
        )
    return result


def _object_projection_or_empty(
    snapshot: Mapping[str, str],
    target_path: str,
) -> dict[str, str]:
    directory, name = _object_identity(target_path)
    metadata_path = f"{directory}/{name}.xml"
    subtree = f"{directory}/{name}/"
    return {
        path: digest
        for path, digest in snapshot.items()
        if path == metadata_path or path.startswith(subtree)
    }


def _object_identity(target_path: str) -> tuple[str, str]:
    try:
        normalized = SourcePath(target_path).value
    except ValueError as exc:
        raise RealisticTaskPackError("task target_path is unsafe") from exc
    parts = normalized.split("/")
    if len(parts) < 2:
        raise RealisticTaskPackError("task target_path cannot identify a metadata object")
    directory = parts[0]
    name = parts[1]
    if name.endswith(".xml"):
        name = name.removesuffix(".xml")
    if not directory or not name or "." in directory or "." in name:
        raise RealisticTaskPackError("task target_path has an invalid metadata identity")
    return directory, name


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


__all__ = [
    "TEST_EXTENSION_ORACLE_MISMATCH_REASON",
    "TEST_ORACLE_MISMATCH_REASON",
    "configuration_target",
    "object_projection",
    "object_projection_matches",
    "verification_projection",
    "verification_projection_matches",
    "verify_task_extension_infobase",
    "verify_task_infobase",
]
