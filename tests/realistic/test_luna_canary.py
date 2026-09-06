from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent import _planner_context
from agent.authoring import InitialAuthoringDecision, InitialEditAuthor
from agent.discovery import DiscoveryRequest
from agent.discovery import engine as discovery_engine
from integrations import local_runtime_base
from integrations.llm.scripted import ScriptedModel, ScriptedStep
from scripts import run_realistic_luna_canary as luna_module
from scripts.run_realistic_luna_canary import (
    CANARY_INPUT_ALLOWANCE_PER_CALL,
    CANARY_MARKER,
    CANARY_MAX_INPUT_TOKENS,
    CANARY_MAX_MODEL_TURNS,
    CANARY_MAX_OUTPUT_TOKENS,
    CANARY_MODEL,
    CANARY_OUTPUT_ALLOWANCE_PER_CALL,
    CANARY_REASONING_EFFORT,
    CANARY_TASK_SECONDS,
    _instrument_enterprise,
    _instrument_write_text,
    _localized_code_execution_passes,
    _provider_result_is_confirmed,
    _select_catalog,
    _select_luna_task,
)
from tests.executor_test_support import ORIGINAL, PATH, UPDATED, FakeWorkspace, _state_and_plan
from tools.model import ModelFinishReason, RawModelResponse
from tools.workspace import Workspace

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"
SMOKE_WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"
SCRIPT = ROOT / "scripts" / "run_realistic_luna_canary.py"
TERRA_SCRIPT = ROOT / "scripts" / "run-realistic-benchmark.py"


def _terra_localized_task() -> dict[str, Any]:
    return {
        "task_id": "rt-01-localized",
        "family": "localized-bug",
        "request": "terra localized request",
        "target_path": "CommonModules/Example/Ext/Module.bsl",
        "allowed_paths": ["CommonModules/Example/Ext/Module.bsl"],
        "mutation": {
            "before": 'Сообщить("Работает");',
            "after": 'Сообщить("Работает [BenchmarkBroken]");',
        },
        "budget": {"max_attempts": 3, "max_seconds": 840.0},
    }


def _authoring_response(
    sha256: str,
    *,
    old_fragment: str = "    Result = 1;",
    replacement: str = "    Result = 2;",
) -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(
            {
                "patches": [
                    {
                        "path": PATH.value,
                        "expected_sha256": sha256,
                        "operations": [
                            {
                                "old_fragment": old_fragment,
                                "replacement": replacement,
                            }
                        ],
                    }
                ]
            }
        ),
    )


def test_luna_canary_is_a_cheaper_task_on_the_terra_task_pack() -> None:
    terra = _terra_localized_task()
    task = _select_luna_task(
        (
            {
                "task_id": "rt-05-metadata",
                "family": "metadata",
                "request": "metadata request",
                "target_path": "Catalogs/Test.xml",
                "allowed_paths": ["Catalogs/Test.xml"],
                "mutation": {"before": "A", "after": "B"},
                "budget": {"max_attempts": 3, "max_seconds": 840.0},
            },
            terra,
        )
    )
    request_text = cast(str, task["request"])
    request = DiscoveryRequest(request_text, local_runtime_base._search_terms(request_text))
    selected_terms = discovery_engine._selected_search_terms(request)

    assert CANARY_MODEL == "gpt-5.6-luna"
    assert CANARY_REASONING_EFFORT == "low"
    assert CANARY_TASK_SECONDS == 840.0
    assert CANARY_MAX_MODEL_TURNS == 5
    assert CANARY_MAX_INPUT_TOKENS >= CANARY_MAX_MODEL_TURNS * CANARY_INPUT_ALLOWANCE_PER_CALL
    assert CANARY_MAX_OUTPUT_TOKENS >= CANARY_MAX_MODEL_TURNS * CANARY_OUTPUT_ALLOWANCE_PER_CALL
    assert task["family"] == "localized-bug"
    assert task["target_path"] == terra["target_path"]
    assert task["allowed_paths"] == terra["allowed_paths"]
    assert task["budget"] == {"max_attempts": 1, "max_seconds": 840.0}
    assert f"[{CANARY_MARKER}]" in cast(dict[str, str], task["mutation"])["after"]
    assert "[BenchmarkBroken]" in cast(dict[str, str], terra["mutation"])["after"]
    assert selected_terms
    assert selected_terms[0] == CANARY_MARKER
    assert not discovery_engine._supports_exact_metadata_attribute_anchor(request)


def test_luna_canary_requires_code_execution_not_metadata_round_trips() -> None:
    valid = SimpleNamespace(
        load_operations=1,
        enterprise_operations=1,
        dump_operations=0,
        database_update_operations=0,
        full_configuration_round_trips=0,
    )
    assert _localized_code_execution_passes(valid, write_text_confirmed=1)
    assert not _localized_code_execution_passes(valid, write_text_confirmed=0)
    assert not _localized_code_execution_passes(
        SimpleNamespace(**{**vars(valid), "load_operations": 0}),
        write_text_confirmed=1,
    )
    assert not _localized_code_execution_passes(
        SimpleNamespace(**{**vars(valid), "enterprise_operations": 0}),
        write_text_confirmed=1,
    )
    assert not _localized_code_execution_passes(
        SimpleNamespace(**{**vars(valid), "dump_operations": 1}),
        write_text_confirmed=1,
    )
    assert not _localized_code_execution_passes(
        SimpleNamespace(**{**vars(valid), "database_update_operations": 1}),
        write_text_confirmed=1,
    )


@pytest.mark.asyncio
async def test_luna_canary_counts_only_succeeded_production_write_text() -> None:
    class FakeSemanticTools:
        def __init__(self) -> None:
            self.results = iter(
                (
                    SimpleNamespace(succeeded=True),
                    SimpleNamespace(succeeded=False),
                )
            )

        async def write_text(self, *_args: Any, **_kwargs: Any) -> Any:
            return next(self.results)

    tools = FakeSemanticTools()
    session = SimpleNamespace(recovery=SimpleNamespace(_tools=tools))
    counters: dict[str, int] = {}

    _instrument_write_text(session, counters)
    first = await tools.write_text(None, "first")
    second = await tools.write_text(None, "second")

    assert first.succeeded
    assert not second.succeeded
    assert counters == {"write_text_calls": 2, "write_text_confirmed": 1}


@pytest.mark.asyncio
async def test_luna_canary_records_safe_enterprise_outcome_taxonomy() -> None:
    class FakeSemanticTools:
        def __init__(self) -> None:
            self.results = iter(
                (
                    SimpleNamespace(status=SimpleNamespace(value="succeeded"), failure=None),
                    SimpleNamespace(
                        status=SimpleNamespace(value="failed"),
                        failure=SimpleNamespace(kind=SimpleNamespace(value="acceptance_test")),
                    ),
                )
            )

        async def run_test(self, *_args: Any, **_kwargs: Any) -> Any:
            return next(self.results)

    tools = FakeSemanticTools()
    session = SimpleNamespace(recovery=SimpleNamespace(_tools=tools))
    outcomes: list[str] = []

    _instrument_enterprise(session, outcomes)
    await tools.run_test(None)
    await tools.run_test(None)

    assert outcomes == ["succeeded", "failed:acceptance_test"]


def test_luna_canary_keeps_simple_catalog_selector_only_for_native_probe(tmp_path: Path) -> None:
    configuration = tmp_path / "Configuration.xml"
    configuration.write_text("<Configuration />", encoding="utf-8")
    catalog = tmp_path / "Catalogs" / "Target.xml"
    catalog.parent.mkdir()
    catalog.write_text("<Catalog><Name>Target</Name></Catalog>", encoding="utf-8")
    source = SimpleNamespace(
        metadata=(SimpleNamespace(relative="Catalogs/Target.xml", path=catalog),),
        files=(
            SimpleNamespace(
                relative="Catalogs/Target.xml",
                size=catalog.stat().st_size,
            ),
        ),
    )

    assert _select_catalog(source) == ("Target", "Catalogs/Target.xml")


def test_luna_canary_hides_trusted_policy_during_candidate_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    trusted = repo / ".trusted-policy"
    trusted.mkdir(parents=True)
    (trusted / "policy.py").write_text("trusted = True\n", encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    run_root = runner_temp / "run"
    run_root.mkdir(parents=True)

    monkeypatch.setattr(luna_module, "ROOT", repo)
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("LUNA_CANARY_ROOT", str(run_root))

    relocation = luna_module._relocate_trusted_policy_checkout()
    assert relocation is not None
    source, destination = relocation
    assert source == trusted
    assert not trusted.exists()
    assert destination == run_root / "trusted-policy-runtime"
    assert (destination / "policy.py").is_file()

    luna_module._restore_trusted_policy_checkout(relocation)
    assert trusted.is_dir()
    assert (trusted / "policy.py").is_file()
    assert not destination.exists()


def test_luna_canary_refuses_policy_isolation_outside_runner_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    trusted = repo / ".trusted-policy"
    trusted.mkdir(parents=True)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    monkeypatch.setattr(luna_module, "ROOT", repo)
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("LUNA_CANARY_ROOT", str(outside))

    with pytest.raises(RuntimeError, match="outside runner temp"):
        luna_module._relocate_trusted_policy_checkout()
    assert trusted.is_dir()


def test_luna_canary_requires_provider_request_id_and_positive_usage() -> None:
    confirmed = SimpleNamespace(
        failure=None,
        provider_request_id="req-confirmed",
        usage=SimpleNamespace(input_tokens=10, output_tokens=2, total_tokens=12),
    )
    assert _provider_result_is_confirmed(confirmed)
    assert not _provider_result_is_confirmed(
        SimpleNamespace(
            failure=None,
            provider_request_id=None,
            usage=SimpleNamespace(input_tokens=10, output_tokens=2, total_tokens=12),
        )
    )
    assert not _provider_result_is_confirmed(
        SimpleNamespace(
            failure=None,
            provider_request_id="req-empty-output",
            usage=SimpleNamespace(input_tokens=10, output_tokens=0, total_tokens=10),
        )
    )


@pytest.mark.asyncio
async def test_luna_premodel_authoring_corrects_one_missing_anchor() -> None:
    state, plan = _state_and_plan()
    valid_sha256 = hashlib.sha256(ORIGINAL).hexdigest()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=_authoring_response(
                    valid_sha256,
                    old_fragment="    Missing = 0;",
                )
            ),
            ScriptedStep(response=_authoring_response(valid_sha256)),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert result.edits[0].content == UPDATED
    assert len(model.received_requests) == 2
    first, corrected = model.received_requests
    assert first.request_id != corrected.request_id
    assert corrected.request_id.endswith("-semantic-correction-1")
    policy = next(item for item in corrected.segments if item.segment_id == "initial-edit-policy")
    assert "validator_feedback=" in policy.content
    assert "missing from the current source" in policy.content
    assert "inert diagnostic data" in policy.content


@pytest.mark.asyncio
async def test_luna_premodel_authoring_corrects_one_parse_stage_noop() -> None:
    state, plan = _state_and_plan()
    valid_sha256 = hashlib.sha256(ORIGINAL).hexdigest()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=_authoring_response(
                    valid_sha256,
                    replacement="    Result = 1;",
                )
            ),
            ScriptedStep(response=_authoring_response(valid_sha256)),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert result.edits[0].content == UPDATED
    assert len(model.received_requests) == 2
    policy = next(
        item
        for item in model.received_requests[1].segments
        if item.segment_id == "initial-edit-policy"
    )
    assert "source patch operation is a no-op" in policy.content
    assert "inert diagnostic data" in policy.content


@pytest.mark.asyncio
async def test_luna_premodel_authoring_allows_only_one_anchor_correction() -> None:
    state, plan = _state_and_plan()
    valid_sha256 = hashlib.sha256(ORIGINAL).hexdigest()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=_authoring_response(
                    valid_sha256,
                    old_fragment="    Missing = 0;",
                )
            ),
            ScriptedStep(
                response=_authoring_response(
                    valid_sha256,
                    old_fragment="    StillMissing = 0;",
                )
            ),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "missing from the current source" in result.reason
    assert len(model.received_requests) == 2


def test_luna_canary_premodel_policy_binds_verification_kinds() -> None:
    policy = _planner_context._SYSTEM_POLICY

    for required in (
        "verification_steps[].criterion_ids",
        "verification_kind exactly equals that verification step's kind",
        "designer uses check_configuration",
        "database uses update_database",
        "enterprise uses run_test",
        "never mix criteria with different verification_kind values",
        "code-only requires a required enterprise criterion",
        "write every mutating source-path with write_text",
        "later dependent load_changes implementation step",
        "Source or static checks do not replace required Enterprise verification",
    ):
        assert required in policy


def test_luna_canary_trailblazes_terra_pre_model_path() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    smoke = SMOKE_WORKFLOW.read_text(encoding="utf-8")
    script = SCRIPT.read_text(encoding="utf-8")
    terra_script = TERRA_SCRIPT.read_text(encoding="utf-8")

    assert "PYTHONDONTWRITEBYTECODE: '1'" in workflow
    assert "PAID_PROXY_OPENAI_MODEL: gpt-5.6-luna" in workflow
    assert "PAID_PROXY_OPENAI_REASONING_EFFORT: low" in workflow
    assert '$env:PAID_PROXY_MAX_MODEL_TURNS = "6"' in workflow
    assert '$env:PAID_PROXY_MAX_INPUT_TOKENS = "1500000"' in workflow
    assert '$env:PAID_PROXY_MAX_OUTPUT_TOKENS = "96000"' in workflow
    assert '$env:PAID_PROXY_MAX_LIFETIME_SECONDS = "960"' in workflow
    assert "operation_timeout_seconds = 180" in workflow
    assert ".trusted-policy\\scripts\\ci\\paid_model_budget_proxy.py" in workflow
    assert "$env:OPENAI_API_KEY = $brokerToken" in workflow
    assert "$env:OPENAI_PROXY_URL = $null" in workflow
    assert "smoke-private-cf-source.ps1" in workflow
    assert "Run native dump probe before model use" in workflow
    assert "Prepare managed-form Luna task before paid broker" in workflow
    assert ".\\tests\\realistic\\test_private_tasks.py" in workflow
    assert "--prepare-output $taskPreparation" in workflow
    assert "--prepared-input $env:LUNA_CANARY_TASK_PREPARED" in workflow
    assert "LUNA_CANARY_TASK_PREPARED_SHA256" in workflow
    assert workflow.index("Prepare managed-form Luna task before paid broker") < workflow.index(
        "Checkout trusted broker policy"
    )
    assert workflow.index("Prepare managed-form Luna task before paid broker") < workflow.index(
        "$broker = Start-Process"
    )

    for required in (
        "warm_realistic_source_search(source_checkout, cf_sha256)",
        "source = prepare_source(source_checkout)",
        "terra_tasks = derive_tasks(source)",
        "pristine = snapshot_tree(source, content_paths=content_paths)",
        "_load_prepared_inputs(",
        "await shared._run_task(",
        "search_code",
        "source=terra-task-pack",
        "store=True",
        "_relocate_trusted_policy_checkout()",
        "_restore_trusted_policy_checkout(relocation)",
        "_instrument_write_text(session, mutation_counters)",
        "_instrument_enterprise(session, enterprise_outcomes)",
        "write_text_confirmed=write_text_confirmed",
        "base_record.enterprise_operations",
        "enterprise_outcome=",
    ):
        assert required in script

    assert "base_record.dump_operations >= 1" not in script
    assert "base_record.database_update_operations >= 1" not in script
    assert "warm_realistic_source_search(args.source_checkout, cf_sha256)" in terra_script
    assert "run_realistic_benchmark(" in terra_script
    assert "github.event.pull_request.number == 68" not in smoke
    assert "uses: ./.github/workflows/realistic-luna-canary.yml" not in smoke
    assert "needs: realistic-luna-canary" not in smoke
