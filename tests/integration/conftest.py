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

from tests.integration.onec_seed_pool import (
    SeedError,
    close_ci_seed_session,
    configure_ci_seed_session,
    try_materialize_enterprise_runtime,
    try_seed_setup_phase,
)

ROOT = Path(__file__).resolve().parents[2]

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


def _loaded_module(name: str) -> ModuleType:
    module = sys.modules.get(name)
    if not isinstance(module, ModuleType):
        raise SeedError(f"expected collected integration module is missing: {name}")
    return module


def _patch_helpers() -> list[Patch]:
    patches: list[Patch] = []
    for name in _SYNC_SETUP_MODULES:
        module = _loaded_module(name)
        original = cast(SyncSetup, getattr(module, "_run_setup_phase"))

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
        setattr(module, "_run_setup_phase", seeded_setup)

    enterprise = _loaded_module("tests.integration.test_enterprise_real_1c")
    async_original = cast(AsyncSetup, getattr(enterprise, "_run_setup_phase"))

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
    setattr(enterprise, "_run_setup_phase", seeded_async_setup)

    prepare_script = cast(Path, getattr(enterprise, "PREPARE_RUNTIME"))
    for name in _RUNTIME_MODULES:
        module = _loaded_module(name)
        original_runtime = cast(RuntimePrepare, getattr(module, "_prepare_runtime"))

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
                prepare_script,
                diagnostics,
            )
            if seeded:
                return
            await _original(runner, run_root, diagnostics)

        patches.append((module, "_prepare_runtime", original_runtime))
        setattr(module, "_prepare_runtime", seeded_runtime)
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
            setattr(module, attribute, original)
        close_ci_seed_session()
