from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from time import perf_counter
from typing import Final

from tests.integration import onec_seed_pool
from tests.integration.onec_seed_pool import SeedError

_ENTERPRISE_SKILLS: Final = "enterprise-cc-skills"
_ENTERPRISE_RUNTIME: Final = "enterprise-runtime"
_MUTABLE_RUNTIME_FILES: Final = (
    Path("web-publish") / "web-publish.ps1",
    Path("web-test") / "engine" / "core" / "session.mjs",
)


def _link_runtime_tree(source: Path, destination: Path) -> tuple[int, int, int]:
    """Hardlink immutable runtime files and privately copy the two intentionally mutated scripts."""
    if destination.exists() or destination.is_symlink():
        raise SeedError("enterprise runtime destination must not already exist")
    mutable = {path.as_posix() for path in _MUTABLE_RUNTIME_FILES}
    linked = 0
    file_count = 0
    total_bytes = 0
    try:
        destination.mkdir()
        for item in sorted(source.rglob("*"), key=lambda path: path.relative_to(source).as_posix()):
            relative = item.relative_to(source)
            target = destination / relative
            if item.is_symlink():
                raise SeedError("enterprise runtime seed contains a link/reparse point")
            if item.is_dir():
                target.mkdir()
                continue
            if not item.is_file():
                raise SeedError("enterprise runtime seed contains an unsupported filesystem entry")
            size = item.stat().st_size
            if relative.as_posix() in mutable:
                shutil.copy2(item, target)
                if item.read_bytes() != target.read_bytes():
                    raise SeedError("mutable enterprise runtime file was not copied exactly")
                if os.path.samefile(item, target):
                    raise SeedError(
                        "mutable enterprise runtime file unexpectedly shares seed storage"
                    )
            else:
                os.link(item, target)
                if not os.path.samefile(item, target):
                    raise SeedError(
                        "enterprise runtime hardlink does not reference the immutable seed"
                    )
                linked += 1
            if target.stat().st_size != size:
                raise SeedError("enterprise runtime materialization changed file size")
            file_count += 1
            total_bytes += size
    except (OSError, SeedError):
        if destination.exists() and not destination.is_symlink():
            shutil.rmtree(destination, ignore_errors=False)
        raise
    return linked, file_count, total_bytes


def _write_materialization_metrics(
    diagnostics: Path,
    *,
    elapsed: float,
    linked_files: int,
    fallback: bool,
) -> None:
    diagnostics.mkdir(parents=True, exist_ok=True)
    path = diagnostics / "enterprise-materialization.json"
    count = 0
    fallback_count = 0
    total_seconds = 0.0
    if path.is_file():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            count = int(previous.get("count", 0))
            fallback_count = int(previous.get("fallback_count", 0))
            total_seconds = float(previous.get("total_seconds", 0.0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            count = 0
            fallback_count = 0
            total_seconds = 0.0
    payload = {
        "schema_version": 1,
        "mode": "hardlink-immutable-copy-mutable",
        "count": count + 1,
        "fallback_count": fallback_count + int(fallback),
        "linked_files_last": linked_files,
        "total_seconds": round(total_seconds + elapsed, 3),
    }
    path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def try_materialize_enterprise_runtime(
    run_root: Path,
    prepare_script: Path,
    diagnostics: Path,
) -> bool:
    """Reuse session-owned immutable Enterprise dependencies without full per-test copies.

    The backend intentionally edits exactly two scripts while hardening/restoring its runtime;
    those files are private byte-for-byte copies. Other prepared dependency files are same-volume
    hardlinks to the run-owned session seed. ensure_enterprise() re-hashes the seed before every
    reuse, and session teardown verifies it again, so any unexpected hardlink write fails closed
    before another test can consume the dependency or before the exact-head gate can pass.
    """
    with onec_seed_pool._GLOBAL_LOCK:
        session = onec_seed_pool._GLOBAL
    if session is None:
        return False

    session.ensure_enterprise(prepare_script)
    session.store.register_consumer_root(run_root)

    skills_target = run_root / "cc-1c-skills"
    if skills_target.exists():
        if not session.store.matches(_ENTERPRISE_SKILLS, skills_target):
            raise SeedError("existing 'cc-1c-skills' does not match immutable seed")
    else:
        session.store.clone(_ENTERPRISE_SKILLS, skills_target)

    runtime_target = run_root / "enterprise-runtime"
    if runtime_target.exists():
        if not session.store.matches(_ENTERPRISE_RUNTIME, runtime_target):
            raise SeedError("existing 'enterprise-runtime' does not match immutable seed")
        linked_files = 0
        elapsed = 0.0
    else:
        source = session.store.root / "seeds" / _ENTERPRISE_RUNTIME
        expected = session.store._records[_ENTERPRISE_RUNTIME]
        started = perf_counter()
        try:
            linked_files, file_count, total_bytes = _link_runtime_tree(source, runtime_target)
            elapsed = perf_counter() - started
            if file_count != expected.file_count or total_bytes != expected.total_bytes:
                raise SeedError("linked enterprise runtime structure does not match immutable seed")
        except OSError:
            if runtime_target.exists() and not runtime_target.is_symlink():
                shutil.rmtree(runtime_target, ignore_errors=False)
            started = perf_counter()
            result = onec_seed_pool.try_materialize_enterprise_runtime(
                run_root,
                prepare_script,
                diagnostics,
            )
            _write_materialization_metrics(
                diagnostics,
                elapsed=perf_counter() - started,
                linked_files=0,
                fallback=True,
            )
            return result

    _write_materialization_metrics(
        diagnostics,
        elapsed=elapsed,
        linked_files=linked_files,
        fallback=False,
    )
    diagnostics.mkdir(parents=True, exist_ok=True)
    (diagnostics / "20-enterprise-runtime.txt").write_text(
        "exit_code=0\nsource=run-owned-session-seed\nmaterialization=linked-immutable\n",
        encoding="utf-8",
    )
    return True
