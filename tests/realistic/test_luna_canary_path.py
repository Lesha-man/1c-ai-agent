from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, cast

import pytest

from agent.discovery import DiscoveryRequest
from agent.discovery import engine as discovery_engine
from integrations import local_runtime_base
from integrations.enterprise.local_backend import _bootstrap_complete
from tests.realistic import shared_source_runner as shared

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_realistic_luna_canary.py"
POST_EDIT_PROBE = ROOT / "scripts" / "run_realistic_post_edit_probe.py"
FORM_PROBE = ROOT / "scripts" / "run_realistic_form_probe.py"
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"


def _load_module(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_script() -> Any:
    return _load_module(SCRIPT, "realistic_luna_canary_script")


def _write_enterprise_bootstrap(run_root: Path) -> None:
    (run_root / "cc-1c-skills").mkdir(parents=True)
    runtime = run_root / "enterprise-runtime"
    (runtime / "web-test").mkdir(parents=True)
    (runtime / "web-publish").mkdir()
    node = runtime / "node"
    node.mkdir()
    (node / "node.exe").write_bytes(b"node")
    (runtime / "playwright-browsers").mkdir()
    apache = runtime / "apache-seed" / "bin"
    apache.mkdir(parents=True)
    (apache / "httpd.exe").write_bytes(b"httpd")
    (run_root / ".onec-ai-enterprise-bootstrap").write_text(
        "onec-ai-enterprise-bootstrap-v1\n",
        encoding="utf-8",
    )


def test_luna_canary_selects_localized_task_from_terra_pack_and_forces_code_search() -> None:
    script = _load_script()
    terra_localized = {
        "task_id": "rt-01-localized",
        "family": "localized-bug",
        "request": "terra request",
        "target_path": "CommonModules/Small/Ext/Module.bsl",
        "allowed_paths": ["CommonModules/Small/Ext/Module.bsl"],
        "mutation": {
            "before": 'Сообщить("Простой текст");',
            "after": 'Сообщить("Простой текст [BenchmarkBroken]");',
        },
        "budget": {"max_attempts": 3, "max_seconds": 840.0},
    }
    terra_metadata = {
        "task_id": "rt-05-metadata",
        "family": "metadata",
        "request": "metadata request",
        "target_path": "Catalogs/Test.xml",
        "allowed_paths": ["Catalogs/Test.xml"],
        "mutation": {"before": "A", "after": "B"},
        "budget": {"max_attempts": 3, "max_seconds": 840.0},
    }

    task = cast(
        dict[str, Any],
        script._select_luna_task((terra_metadata, terra_localized)),
    )
    request_text = cast(str, task["request"])
    request = DiscoveryRequest(request_text, local_runtime_base._search_terms(request_text))
    selected_terms = discovery_engine._selected_search_terms(request)

    assert task["family"] == "localized-bug"
    assert task["task_id"] == "realistic-luna-localized-canary"
    assert task["target_path"] == terra_localized["target_path"]
    assert task["allowed_paths"] == terra_localized["allowed_paths"]
    assert task["budget"] == {"max_attempts": 1, "max_seconds": 840.0}
    assert "[BenchmarkLunaBroken]" in cast(dict[str, str], task["mutation"])["after"]
    assert "[BenchmarkBroken]" in cast(dict[str, str], terra_localized["mutation"])["after"]
    assert selected_terms
    assert selected_terms[0] == "BenchmarkLunaBroken"
    assert not discovery_engine._supports_exact_metadata_attribute_anchor(request)


def test_post_edit_probe_applies_only_exact_marker_removal() -> None:
    probe = _load_module(POST_EDIT_PROBE, "realistic_post_edit_probe_script")
    source = '\ufeffСообщить("Текст[BenchmarkLunaBroken]");\r\n'

    repaired = probe._exact_marker_repair(source)

    assert repaired == '\ufeffСообщить("Текст");\r\n'


def test_managed_form_probe_is_unpaid_and_extension_first() -> None:
    probe = FORM_PROBE.read_text(encoding="utf-8")

    assert "session.run(" not in probe
    assert "model_invocations=0" in probe
    assert "ChangeMode.EXTENSION_FIRST" in probe
    assert "_load_prepared_inputs" in probe
    assert "_attest_prepared_extension_template" in probe
    assert "_disable_paid_review_for_unpaid_probe(executor)" in probe
    assert "_prepare_task_extension_template" not in probe
    assert "verify_task_extension_infobase" in probe
    assert "managed-form deterministic execution did not run UpdateDBCfg" in probe
    assert "managed-form Enterprise field-usability verification failed" in probe
    assert WORKFLOW.exists()


def test_managed_form_probe_disables_only_paid_review_seam() -> None:
    probe = _load_module(FORM_PROBE, "realistic_form_probe_unpaid_review")
    review_calls: list[str] = []

    async def review(*_args: Any, **_kwargs: Any) -> None:
        review_calls.append("called")

    class Executor:
        def __init__(self) -> None:
            self._before_load_review = review
            self.sentinel = object()

    executor = Executor()
    sentinel = executor.sentinel

    probe._disable_paid_review_for_unpaid_probe(executor)

    assert executor._before_load_review is None
    assert executor.sentinel is sentinel
    assert review_calls == []


def test_managed_form_probe_requires_production_review_seam_before_disabling() -> None:
    probe = _load_module(FORM_PROBE, "realistic_form_probe_review_guard")

    class Executor:
        pass

    with pytest.raises(RuntimeError, match="production final-review seam is unavailable"):
        probe._disable_paid_review_for_unpaid_probe(Executor())


def test_managed_form_probe_resolves_executor_through_runtime_wrapper() -> None:
    probe = _load_module(FORM_PROBE, "realistic_form_probe_wiring")

    class Executor:
        async def execute(self) -> None:
            return None

    class Core:
        def __init__(self, executor: Any) -> None:
            self._form_executor = executor

    class Wrapper:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

    executor = Executor()
    wrapped = Wrapper(Wrapper(Core(executor)))

    assert probe._production_form_executor(wrapped) is executor


def test_luna_enterprise_bootstrap_moves_between_sequential_run_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner_temp = tmp_path / "runner-temp"
    canary_root = runner_temp / "canary"
    source_run = canary_root / "post-edit-run"
    paid_run = canary_root / "paid-run"
    source_run.mkdir(parents=True)
    paid_run.mkdir()
    _write_enterprise_bootstrap(source_run)
    sentinel = source_run / "enterprise-runtime" / "web-test" / "cache-sentinel.txt"
    sentinel.write_text("pinned-runtime", encoding="utf-8")
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("LUNA_CANARY_ROOT", str(canary_root))

    assert _bootstrap_complete(source_run)
    assert shared._export_luna_enterprise_bootstrap(source_run)
    cache = canary_root / "enterprise-bootstrap-cache"
    assert not _bootstrap_complete(source_run)
    assert _bootstrap_complete(cache)

    assert shared._reuse_luna_enterprise_bootstrap(paid_run)
    assert not cache.exists()
    assert _bootstrap_complete(paid_run)
    copied_sentinel = paid_run / "enterprise-runtime" / "web-test" / "cache-sentinel.txt"
    assert copied_sentinel.read_text(encoding="utf-8") == "pinned-runtime"
    assert not shared._reuse_luna_enterprise_bootstrap(paid_run)


def test_luna_enterprise_bootstrap_rejects_cache_outside_runner_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner_temp = tmp_path / "runner-temp"
    canary_root = tmp_path / "outside-canary"
    run_root = canary_root / "run"
    runner_temp.mkdir()
    run_root.mkdir(parents=True)
    _write_enterprise_bootstrap(run_root)
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("LUNA_CANARY_ROOT", str(canary_root))

    with pytest.raises(RuntimeError, match="outside runner temp"):
        shared._export_luna_enterprise_bootstrap(run_root)


def test_luna_enterprise_bootstrap_rejects_partial_cache_before_touching_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner_temp = tmp_path / "runner-temp"
    canary_root = runner_temp / "canary"
    cache = canary_root / "enterprise-bootstrap-cache"
    paid_run = canary_root / "paid-run"
    cache.mkdir(parents=True)
    (cache / "cc-1c-skills").mkdir()
    paid_run.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("LUNA_CANARY_ROOT", str(canary_root))

    with pytest.raises(RuntimeError, match="cache is incomplete"):
        shared._reuse_luna_enterprise_bootstrap(paid_run)

    assert tuple(paid_run.iterdir()) == ()
