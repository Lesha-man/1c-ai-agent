from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import integrations  # noqa: E402
from integrations import effective_configuration as effective_configuration_module  # noqa: E402
from integrations.effective_configuration import (  # noqa: E402
    EffectiveConfigurationError,
    ExistingExtensionInput,
    normalize_existing_extensions,
    source_tree_fingerprint,
)

EXPECTED_BASE_PROFILE = "owner-real-cf"
EXPECTED_EFFECTIVE_PROFILE = "owner-real-effective-v1"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PROVENANCE_IDENTITY = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9._:+-]{0,255}")
_MAX_EXTENSIONS = 16
_EXTENSION_KEYS = frozenset(
    {
        "name",
        "source_root",
        "source_origin",
        "source_revision",
        "source_fingerprint",
        "active",
        "safe_mode",
    }
)
_EFFECTIVE_KEYS = frozenset({"schema_version", "profile", "base_profile", "run_root", "extensions"})


class EffectiveRuntimePolicyError(RuntimeError):
    pass


def _absolute(path: str | Path) -> Path:
    return Path(os.path.abspath(path))


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _is_real_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not _link_like(info)


def _is_real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _contained(path: str | Path, root: Path, label: str) -> Path:
    candidate = _absolute(path)
    base = _absolute(root)
    if candidate == base or base not in candidate.parents:
        raise EffectiveRuntimePolicyError(f"{label} is outside the prepared run root")
    return candidate


def _load_object(path: Path, label: str) -> dict[str, Any]:
    if not _is_real_file(path):
        raise EffectiveRuntimePolicyError(f"{label} must be a real file")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EffectiveRuntimePolicyError(f"{label} is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise EffectiveRuntimePolicyError(f"{label} must contain one JSON object")
    return value


def _identity(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise EffectiveRuntimePolicyError(f"{label} must be a string")
    text = value.strip()
    if _PROVENANCE_IDENTITY.fullmatch(text) is None:
        raise EffectiveRuntimePolicyError(f"{label} is not a sanitized identity")
    return text


def _base_run_root(prepared_manifest: Path) -> Path:
    prepared = _load_object(_absolute(prepared_manifest), "prepared private source manifest")
    if not {"schema_version", "profile", "run_root"}.issubset(prepared):
        raise EffectiveRuntimePolicyError("prepared private source manifest is incomplete")
    if prepared.get("schema_version") != 1 or prepared.get("profile") != EXPECTED_BASE_PROFILE:
        raise EffectiveRuntimePolicyError("prepared private source manifest is not trusted")
    raw_run_root = prepared.get("run_root")
    if not isinstance(raw_run_root, str) or not raw_run_root.strip():
        raise EffectiveRuntimePolicyError("prepared run root is missing")
    run_root = _absolute(raw_run_root)
    if not _is_real_directory(run_root):
        raise EffectiveRuntimePolicyError("prepared run root must be a real directory")
    return run_root


def _effective_extensions(
    effective_manifest: Path | None,
    *,
    run_root: Path,
) -> tuple[dict[str, object], ...]:
    if effective_manifest is None:
        return ()
    payload = _load_object(_absolute(effective_manifest), "prepared effective extension manifest")
    if set(payload) != _EFFECTIVE_KEYS:
        raise EffectiveRuntimePolicyError("prepared effective manifest fields differ from policy")
    if payload.get("schema_version") != 1:
        raise EffectiveRuntimePolicyError("prepared effective manifest schema is not trusted")
    if payload.get("profile") != EXPECTED_EFFECTIVE_PROFILE:
        raise EffectiveRuntimePolicyError("prepared effective profile is not trusted")
    if payload.get("base_profile") != EXPECTED_BASE_PROFILE:
        raise EffectiveRuntimePolicyError("prepared effective base profile is not trusted")
    raw_sidecar_root = payload.get("run_root")
    if not isinstance(raw_sidecar_root, str) or _absolute(raw_sidecar_root) != run_root:
        raise EffectiveRuntimePolicyError("prepared effective manifest run root differs from base")
    raw = payload.get("extensions")
    if not isinstance(raw, list) or not raw or len(raw) > _MAX_EXTENSIONS:
        raise EffectiveRuntimePolicyError(
            "prepared effective profile requires a bounded non-empty extension list"
        )

    parsed: list[ExistingExtensionInput] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or any(not isinstance(key, str) for key in item):
            raise EffectiveRuntimePolicyError(f"prepared extension {index} must be one JSON object")
        if set(item) != _EXTENSION_KEYS:
            raise EffectiveRuntimePolicyError(
                f"prepared extension {index} fields differ from the trusted schema"
            )
        name = item.get("name")
        if not isinstance(name, str) or _IDENTIFIER.fullmatch(name.strip()) is None:
            raise EffectiveRuntimePolicyError(f"prepared extension {index} has an invalid name")
        name = name.strip()
        if item.get("active") is not True or item.get("safe_mode") is not True:
            raise EffectiveRuntimePolicyError(
                f"prepared extension {name} weakens the supported attachment policy"
            )
        origin = _identity(item.get("source_origin"), f"prepared extension {name} origin")
        revision = _identity(item.get("source_revision"), f"prepared extension {name} revision")
        fingerprint = item.get("source_fingerprint")
        if not isinstance(fingerprint, str) or _SHA256.fullmatch(fingerprint) is None:
            raise EffectiveRuntimePolicyError(f"prepared extension {name} fingerprint is malformed")
        raw_source = item.get("source_root")
        if not isinstance(raw_source, str) or not raw_source.strip():
            raise EffectiveRuntimePolicyError(f"prepared extension {name} source root is missing")
        source = _contained(raw_source, run_root, f"prepared extension {name} source")
        if not _is_real_directory(source):
            raise EffectiveRuntimePolicyError(
                f"prepared extension {name} source must be a real directory"
            )
        try:
            extension = ExistingExtensionInput(
                name,
                source,
                origin,
                revision,
                active=True,
                safe_mode=True,
                source_fingerprint=fingerprint,
            )
            if source_tree_fingerprint(source) != fingerprint:
                raise EffectiveConfigurationError("source fingerprint changed")
        except EffectiveConfigurationError as exc:
            raise EffectiveRuntimePolicyError(
                f"prepared extension {name} source failed trusted validation"
            ) from exc
        parsed.append(extension)

    try:
        normalized = normalize_existing_extensions(tuple(parsed))
    except EffectiveConfigurationError as exc:
        raise EffectiveRuntimePolicyError("prepared extension set is invalid") from exc
    return tuple(
        {
            "name": item.name,
            "source_root": str(item.source_root),
            "source_origin": item.source_origin,
            "source_revision": item.source_revision,
            "source_fingerprint": item.source_fingerprint or "",
            "active": True,
            "safe_mode": True,
        }
        for item in normalized
    )


def _trusted_extensions(
    prepared_manifest: Path,
    effective_manifest: Path | None,
) -> tuple[dict[str, object], ...]:
    for label, module in (
        ("integrations package", integrations),
        ("effective configuration module", effective_configuration_module),
    ):
        location = getattr(module, "__file__", None)
        if not isinstance(location, str) or ROOT not in Path(location).resolve().parents:
            raise EffectiveRuntimePolicyError(
                f"effective runtime policy imported non-trusted {label}"
            )
    run_root = _base_run_root(prepared_manifest)
    return _effective_extensions(effective_manifest, run_root=run_root)


def _assert_trusted_runtime_base(runtime: dict[str, Any]) -> None:
    if (
        runtime.get("source_origin") != EXPECTED_BASE_PROFILE
        or runtime.get("change_mode") != "direct"
    ):
        raise EffectiveRuntimePolicyError("runtime base policy is not trusted")


def materialize(
    base_config: Path,
    prepared_manifest: Path,
    output_config: Path,
    *,
    effective_manifest: Path | None = None,
) -> None:
    base_path = _absolute(base_config)
    output_path = _absolute(output_config)
    base = _load_object(base_path, "base runtime config")
    _assert_trusted_runtime_base(base)
    if base.get("schema_version") != 3 or "preexisting_extensions" in base:
        raise EffectiveRuntimePolicyError(
            "base runtime template must be schema-v3 without pre-existing extensions"
        )
    extensions = _trusted_extensions(prepared_manifest, effective_manifest)

    result = dict(base)
    if extensions:
        result["schema_version"] = 4
        result["preexisting_extensions"] = list(extensions)
    if not _is_real_directory(output_path.parent):
        raise EffectiveRuntimePolicyError("effective runtime output parent is unavailable")
    forbidden = {base_path, _absolute(prepared_manifest)}
    if effective_manifest is not None:
        forbidden.add(_absolute(effective_manifest))
    if output_path in forbidden:
        raise EffectiveRuntimePolicyError("effective runtime output must be a new file")
    if output_path.exists() or output_path.is_symlink():
        raise EffectiveRuntimePolicyError("effective runtime output already exists")

    encoded = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temporary = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output_path)
    except OSError as exc:
        raise EffectiveRuntimePolicyError(
            "could not persist trusted effective runtime config"
        ) from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def validate(
    runtime_config: Path,
    prepared_manifest: Path,
    *,
    effective_manifest: Path | None = None,
) -> None:
    runtime = _load_object(_absolute(runtime_config), "runtime config")
    _assert_trusted_runtime_base(runtime)
    extensions = _trusted_extensions(prepared_manifest, effective_manifest)
    actual = runtime.get("preexisting_extensions")
    if extensions:
        if runtime.get("schema_version") != 4 or actual != list(extensions):
            raise EffectiveRuntimePolicyError(
                "runtime pre-existing extension inputs differ from the trusted prepared manifest"
            )
    elif runtime.get("schema_version") != 3 or actual not in (None, []):
        raise EffectiveRuntimePolicyError(
            "base-only runtime differs from the trusted prepared manifest"
        )


def _add_common_inputs(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prepared-manifest", required=True, type=Path)
    parser.add_argument("--effective-manifest", type=Path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bind or validate trusted private effective-source runtime state."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    materialize_parser = subparsers.add_parser("materialize")
    materialize_parser.add_argument("--base-config", required=True, type=Path)
    materialize_parser.add_argument("--output-config", required=True, type=Path)
    _add_common_inputs(materialize_parser)

    validate_parser = subparsers.add_parser("validate")
    validate_parser.add_argument("--runtime-config", required=True, type=Path)
    _add_common_inputs(validate_parser)
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.command == "materialize":
            materialize(
                args.base_config,
                args.prepared_manifest,
                args.output_config,
                effective_manifest=args.effective_manifest,
            )
        else:
            validate(
                args.runtime_config,
                args.prepared_manifest,
                effective_manifest=args.effective_manifest,
            )
    except EffectiveRuntimePolicyError as exc:
        print(f"effective runtime policy failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
