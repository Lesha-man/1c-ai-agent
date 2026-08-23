from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from functools import wraps
from pathlib import Path
from types import ModuleType
from typing import cast
from uuid import uuid4

import pytest

from tests.integration.onec_enterprise_seed import try_materialize_enterprise_runtime
from tests.integration.onec_seed_pool import (
    close_ci_seed_session,
    configure_ci_seed_session,
    try_seed_setup_phase,
)

ROOT = Path(__file__).resolve().parents[2]
PREPARE_RUNTIME = ROOT / "scripts" / "ci" / "prepare-enterprise-web-test.ps1"

_SYNC_SETUP_MODULES = (
    "tests.integration.test_acceptance_retry_onec_integration",
    "tests.integration.test_executor_onec_integration",
    "tests.integration.test_form_onec_integration",
    "tests.integration.test_metadata_inspection_onec_integration",
    "tests.integration.test_metadata_plan_onec_integration",
    "tests.integration.test_mutation_classification_onec_integration",
    "tests.integration.test_onec_cli_adapter_integration",
    "tests.integration.test_onec_mcp_adapter_integration",
)
_RUNTIME_MODULES = (
    "tests.integration.test_enterprise_real_1c",
    "tests.integration.test_form_onec_integration",
)

SyncSetup = Callable[[Path, list[str], Path, str], None]
AsyncSetup = Callable[[object, Path, tuple[str, ...], Path, str], Awaitable[None]]
RuntimePrepare = Callable[[object, Path, Path], Awaitable[None]]
Patch = tuple[ModuleType, str, object]


def _loaded_module(name: str) -> ModuleType | None:
    stem = name.rsplit(".", 1)[-1]
    expected = (ROOT / "tests" / "integration" / f"{stem}.py").resolve()
    # Pytest can choose a synthetic import name depending on collection/import mode.
    # Bind helpers by the exact repository-controlled source file instead of guessing
    # the module key so every collected consumer receives the same seed policy.
    for module in tuple(sys.modules.values()):
        if not isinstance(module, ModuleType):
            continue
        module_file = getattr(module, "__file__", None)
        if module_file is None:
            continue
        if Path(module_file).resolve() == expected:
            return module
    return None


def _patch_helpers() -> list[Patch]:
    patches: list[Patch] = []
    for name in _SYNC_SETUP_MODULES:
        module = _loaded_module(name)
        if module is None:
            continue
        original = cast(SyncSetup, module.__dict__["_run_setup_phase"])

        @wraps(original)
        def seeded_setup(
            executable: Path,
            arguments: list[str],
            diagnostics: Path,
            phase: str,
            *,
            _original: SyncSetup = original,
        ) -> None:
            if try_seed_setup_phase(executable, arguments, diagnostics, phase):
                return
            _original(executable, arguments, diagnostics, phase)

        patches.append((module, "_run_setup_phase", original))
        module.__dict__["_run_setup_phase"] = seeded_setup

    enterprise = _loaded_module("tests.integration.test_enterprise_real_1c")
    if enterprise is not None:
        async_original = cast(AsyncSetup, enterprise.__dict__["_run_setup_phase"])

        @wraps(async_original)
        async def seeded_async_setup(
            runner: object,
            executable: Path,
            arguments: tuple[str, ...],
            diagnostics: Path,
            phase: str,
        ) -> None:
            seeded = await asyncio.to_thread(
                try_seed_setup_phase,
                executable,
                arguments,
                diagnostics,
                phase,
            )
            if seeded:
                return
            await async_original(runner, executable, arguments, diagnostics, phase)

        patches.append((enterprise, "_run_setup_phase", async_original))
        enterprise.__dict__["_run_setup_phase"] = seeded_async_setup

    for name in _RUNTIME_MODULES:
        module = _loaded_module(name)
        if module is None:
            continue
        original_runtime = cast(RuntimePrepare, module.__dict__["_prepare_runtime"])

        @wraps(original_runtime)
        async def seeded_runtime(
            runner: object,
            run_root: Path,
            diagnostics: Path,
            *,
            _original: RuntimePrepare = original_runtime,
        ) -> None:
            seeded = await asyncio.to_thread(
                try_materialize_enterprise_runtime,
                run_root,
                PREPARE_RUNTIME,
                diagnostics,
            )
            if seeded:
                return
            await _original(runner, run_root, diagnostics)

        patches.append((module, "_prepare_runtime", original_runtime))
        module.__dict__["_prepare_runtime"] = seeded_runtime
    return patches


@pytest.fixture(scope="session", autouse=True)
def _run_owned_onec_seed_session(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    if os.name != "nt":
        yield
        return

    base_temp = tmp_path_factory.getbasetemp()
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics = (
        Path(configured_diagnostics) / "seed-session"
        if configured_diagnostics
        else base_temp / "seed-session-diagnostics"
    )
    seed_root = base_temp / f"onec-ci-seeds-{uuid4().hex}"
    configure_ci_seed_session(
        seed_root,
        diagnostics,
        allowed_consumer_roots=(base_temp, ROOT / ".tmp-integration"),
    )

    patches: list[Patch] = []
    try:
        patches = _patch_helpers()
        yield
    finally:
        for module, attribute, original in reversed(patches):
            module.__dict__[attribute] = original
        close_ci_seed_session()
