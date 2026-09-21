from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agent.change_policy import ChangeMode
from tests.realistic.shared_source_runner import (
    _cleanup_shared_session,
    _extension_change_in_target_scope,
    _restore_seed,
    _seed_shared_source,
    _workspace_oracle,
)


def _task() -> dict[str, object]:
    return {
        "target_path": "CommonModules/Example/Ext/Module.bsl",
        "mutation": {
            "before": 'Message("Работает");',
            "after": 'Message("Работает [BenchmarkBroken]");',
        },
    }


def test_shared_source_seed_mutates_only_target_and_restores(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = source / "CommonModules" / "Example" / "Ext" / "Module.bsl"
    other = source / "CommonModules" / "Other" / "Ext" / "Module.bsl"
    target.parent.mkdir(parents=True)
    other.parent.mkdir(parents=True)
    original = 'Procedure Run()\n    Message("Работает");\nEndProcedure\n'.encode()
    target.write_bytes(original)
    other.write_bytes(b"unchanged")

    seed = _seed_shared_source(source, _task())

    assert b"BenchmarkBroken" in target.read_bytes()
    assert other.read_bytes() == b"unchanged"
    assert _restore_seed(seed)
    assert target.read_bytes() == original
    assert other.read_bytes() == b"unchanged"


def test_shared_source_cleanup_rolls_back_before_pristine_restore(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = source / "CommonModules" / "Example" / "Ext" / "Module.bsl"
    target.parent.mkdir(parents=True)
    original = 'Message("Работает");'.encode()
    target.write_bytes(original)
    seed = _seed_shared_source(source, _task())

    calls: list[str] = []
    run_root = tmp_path / "run"
    run_root.mkdir()

    class Workspace:
        def rollback_task(self) -> None:
            calls.append("rollback")

        def quick_snapshot_matches(self, baseline: object) -> bool:
            assert baseline == "baseline"
            calls.append("quick-check")
            return True

        def cleanup(self) -> None:
            calls.append("workspace-cleanup")

    class Environment:
        settings = SimpleNamespace(run_root=run_root)

        def cleanup(self) -> None:
            calls.append("environment-cleanup")

    session = cast(
        Any,
        SimpleNamespace(
            environment=Environment(),
            workspace=Workspace(),
            store=SimpleNamespace(load_manifest=lambda: SimpleNamespace(baseline="baseline")),
            paths=SimpleNamespace(effective_extension_source_root=None),
        ),
    )

    assert _cleanup_shared_session(session, seed)
    assert target.read_bytes() == original
    assert calls == [
        "environment-cleanup",
        "rollback",
        "quick-check",
        "workspace-cleanup",
    ]


def test_extension_mode_keeps_seeded_base_as_workspace_oracle() -> None:
    pristine = {"Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "oracle"}
    seeded = {"Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "task-input"}

    assert _workspace_oracle(ChangeMode.DIRECT, pristine, seeded) is pristine
    assert _workspace_oracle(ChangeMode.EXTENSION_FIRST, pristine, seeded) is seeded


def test_extension_change_scope_accepts_only_task_owned_target_tree() -> None:
    target = "Catalogs/Items/Forms/ItemForm/Ext/Form.xml"

    assert _extension_change_in_target_scope("extension/Configuration.xml", target)
    assert _extension_change_in_target_scope("extension/Catalogs/Items.xml", target)
    assert _extension_change_in_target_scope(
        "extension/Catalogs/Items/Forms/ItemForm/Ext/Form.xml",
        target,
    )
    assert not _extension_change_in_target_scope(
        "base_configuration/Catalogs/Items/Forms/ItemForm/Ext/Form.xml",
        target,
    )
    assert not _extension_change_in_target_scope("extension/Catalogs/Other.xml", target)
