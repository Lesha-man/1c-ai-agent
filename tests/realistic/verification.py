from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from xml.etree import ElementTree

from integrations.local_runtime import LocalRuntimeSession
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_cli import resolve_onec_executable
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
    scope = OperationScope.partial((ResourceRef.from_target(target),))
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
        print("Realistic independent verifier: phase=dump-object state=started", flush=True)
        dumped = await mcp.dump_objects((target,), scope, controls)
        print(
            "Realistic independent verifier: phase=dump-object state=completed "
            f"status={dumped.status.value}",
            flush=True,
        )
        if dumped.status is not OperationStatus.SUCCEEDED:
            return False, "independent TEST object dump failed"

        phase = "oracle-compare"
        expected_object = object_projection(pristine, target_path)
        hashed_paths = tuple(
            path for path, value in expected_object.items() if value.startswith("sha256:")
        )
        actual = snapshot_tree(dump_root, content_paths=hashed_paths)
        matched = object_projection_matches(pristine, actual, target_path)
        print(
            "Realistic independent verifier: phase=oracle-compare state=completed "
            f"matched={str(matched).lower()}",
            flush=True,
        )
        if not matched:
            return False, TEST_ORACLE_MISMATCH_REASON
        return True, None
    except Exception as exc:  # noqa: BLE001
        failed = True
        print(
            "Realistic independent verifier error: "
            f"phase={phase} class={type(exc).__name__}",
            flush=True,
        )
        raise
    finally:
        try:
            await mcp.close()
        except Exception as exc:  # noqa: BLE001
            print(
                "Realistic independent verifier error: "
                f"phase=close class={type(exc).__name__}",
                flush=True,
            )
            if not failed:
                raise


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
    directory, name = _object_identity(target_path)
    metadata_path = f"{directory}/{name}.xml"
    subtree = f"{directory}/{name}/"
    result = {
        path: digest
        for path, digest in snapshot.items()
        if path == metadata_path or path.startswith(subtree)
    }
    if not result:
        raise RealisticTaskPackError(
            f"metadata object is absent from source snapshot: {directory}/{name}"
        )
    return result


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
    "TEST_ORACLE_MISMATCH_REASON",
    "configuration_target",
    "object_projection",
    "object_projection_matches",
    "verify_task_infobase",
]
