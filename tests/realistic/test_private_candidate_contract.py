from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "scripts" / "run-realistic-benchmark.py"
TASKS = ROOT / "tests" / "realistic" / "private_tasks.py"
RUNTIME = ROOT / "tests" / "realistic" / "runner.py"
INIT = ROOT / "tests" / "realistic" / "__init__.py"


def test_candidate_runner_uses_only_trusted_private_source_identity() -> None:
    text = ENTRYPOINT.read_text(encoding="utf-8")
    assert "ONEC_REALISTIC_SOURCE_PROFILE" in text
    assert "ONEC_REALISTIC_CF_SHA256" in text
    assert "owner-real-cf" in text
    assert 'source_origin=f"private-profile:{profile}"' in text
    assert "configuration_check_profile=ConfigurationCheckProfile.SERVER" in text
    assert "1C-Gitter" not in text
    assert "Stepa86" not in text
    assert "C:\\1c-ai-sources" not in text
    assert "load_manifest" not in text
    assert "source_fetch" not in text


def test_candidate_runner_disables_bytecode_before_runtime_repo_imports() -> None:
    tree = ast.parse(ENTRYPOINT.read_text(encoding="utf-8"))

    repo_roots = {"agent", "integrations", "tests", "tools"}
    top_level_repo_imports = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and node.module.split(".", 1)[0] in repo_roots
    ]
    assert top_level_repo_imports == []

    run = next(
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run"
    )
    bytecode_guard = run.body[0]
    assert isinstance(bytecode_guard, ast.Assign)
    assert isinstance(bytecode_guard.targets[0], ast.Attribute)
    assert isinstance(bytecode_guard.targets[0].value, ast.Name)
    assert bytecode_guard.targets[0].value.id == "sys"
    assert bytecode_guard.targets[0].attr == "dont_write_bytecode"
    assert isinstance(bytecode_guard.value, ast.Constant)
    assert bytecode_guard.value.value is True

    runtime_imports = [
        node
        for node in run.body[1:]
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and node.module.split(".", 1)[0] in repo_roots
    ]
    assert runtime_imports


def test_realistic_harness_requires_a_live_model_dispatch_and_unexhausted_budget() -> None:
    text = RUNTIME.read_text(encoding="utf-8")

    assert '"model-dispatch-observed": ledger.dispatched_calls > 0' in text
    assert '"paid-budget-not-exhausted": not ledger.exhausted' in text


def test_runtime_derived_tasks_do_not_embed_owner_configuration_names() -> None:
    text = TASKS.read_text(encoding="utf-8")
    assert "1C-Gitter" not in text
    assert "Stepa86" not in text
    assert "C:\\1c-ai-sources" not in text
    assert "derive_tasks" in text
    assert "Configuration.xml" in text


def test_candidate_has_no_removed_public_source_compatibility_shim() -> None:
    runtime = RUNTIME.read_text(encoding="utf-8")
    package = INIT.read_text(encoding="utf-8")
    assert "from .pack" not in runtime
    assert "from .provenance" not in runtime
    assert "load_manifest" not in runtime
    assert "sys.modules" not in package
    assert "from .private_tasks" in runtime
