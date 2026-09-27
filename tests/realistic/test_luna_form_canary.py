from __future__ import annotations

import hashlib
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent._final_review_documentation import MAX_REVIEW_FOLLOW_UP_CALLS
from agent._planner_types import PlannerBudget
from agent.final_review_runtime import (
    _compact_form_adoption_payload,
    _compact_form_review_scope,
    _select_review_supporting_evidence,
)
from agent.planner import PlanChangeClass
from agent.state import EvidenceKind, EvidenceRef, TaskState
from integrations.effective_configuration import source_tree_fingerprint
from integrations.form_extension_policy import is_semantically_empty_form_module
from scripts.run_realistic_form_canary import (
    FORM_CANARY_MAX_INPUT_TOKENS,
    FORM_CANARY_MAX_MODEL_TURNS,
    FORM_CANARY_MAX_OUTPUT_TOKENS,
    PreparedFormExtensionTemplate,
    _form_execution_passes,
    _instrument_form_edit,
    _load_prepared_inputs,
    _prepare_task_extension_template,
    _write_prepared_inputs,
)
from scripts.run_realistic_luna_canary import (
    CANARY_INPUT_ALLOWANCE_PER_CALL,
    CANARY_OUTPUT_ALLOWANCE_PER_CALL,
)
from tests.realistic import luna_form_task
from tests.realistic.instrumentation import (
    _safe_final_review_reason,
    _safe_review_path_shapes,
    _safe_stage_reason,
)
from tests.realistic.luna_form_task import (
    FORM_CANARY_CONTROL,
    FORM_CANARY_SECONDS,
    FORM_CANARY_TASK_ID,
    build_form_plan,
    form_request_from_task,
)
from tools.onec import CapabilityName

NOW = "2026-09-05T00:00:00+00:00"


def _task() -> dict[str, object]:
    reference = (
        f"Catalog.GoldenItem.Form.ObjectForm.InputField.{FORM_CANARY_CONTROL}.Attribute.Description"
    )
    return {
        "task_id": FORM_CANARY_TASK_ID,
        "family": "form",
        "request": "Add the exact managed-form field.",
        "target_path": "Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml",
        "allowed_paths": ["Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"],
        "mutation": {"before": f"<Form>{FORM_CANARY_CONTROL}</Form>", "after": "<Form />"},
        "budget": {"max_attempts": 1, "max_seconds": FORM_CANARY_SECONDS},
        "form": {
            "object_type": "Catalog",
            "object_name": "GoldenItem",
            "form_name": "ObjectForm",
            "control_name": FORM_CANARY_CONTROL,
            "attribute_name": "Description",
            "resource_reference": reference,
        },
    }


def _state_with_discovery_evidence(evidence_ids: tuple[str, ...]) -> TaskState:
    return cast(
        TaskState,
        SimpleNamespace(
            evidence=tuple(
                SimpleNamespace(
                    evidence_id=evidence_id,
                    source="agent.discovery.source",
                )
                for evidence_id in evidence_ids
            ),
            plan_revisions=(),
        ),
    )


def test_managed_form_extension_template_uses_pinned_cfe_init_without_model_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "base"
    skills = tmp_path / "skills"
    output = tmp_path / "output"
    base.mkdir()
    output.mkdir()
    script = skills / ".claude" / "skills" / "cfe-init" / "scripts" / "cfe-init.ps1"
    script.parent.mkdir(parents=True)
    script.write_text("Write-Host pinned", encoding="utf-8")
    captured: dict[str, object] = {}

    def run(command: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured["env"] = kwargs["env"]
        destination = Path(command[command.index("-OutputDir") + 1])
        destination.mkdir()
        (destination / "Configuration.xml").write_text("<MetaDataObject/>", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "prepared", "")

    monkeypatch.setenv("OPENAI_API_KEY", "broker-token")
    monkeypatch.setenv("ONEC_PAID_MODEL_BROKER_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(shutil, "which", lambda _name: "powershell.exe")
    monkeypatch.setattr(subprocess, "run", run)

    extension = _prepare_task_extension_template(base, skills, output)

    command = cast(tuple[str, ...], captured["command"])
    environment = cast(dict[str, str], captured["env"])
    assert extension == output / "extension-template"
    assert command[command.index("-ConfigPath") + 1] == str(base.resolve())
    assert command[command.index("-Purpose") + 1] == "Patch"
    assert "-NoRole" in command
    assert "OPENAI_API_KEY" not in environment
    assert "ONEC_PAID_MODEL_BROKER_URL" not in environment


def test_managed_form_prepared_state_binds_reusable_extension_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "run"
    run_root.mkdir()
    prepared_path = run_root / "luna-task-prepared.json"
    extension_root = run_root / "managed-form-extension-prepared" / "extension-template"
    extension_root.mkdir(parents=True)
    (extension_root / "Configuration.xml").write_text(
        "<MetaDataObject/>",
        encoding="utf-8",
    )
    prepared_extension = PreparedFormExtensionTemplate(
        extension_root,
        source_tree_fingerprint(extension_root),
        "a" * 64,
    )
    task = _task()
    target = cast(str, task["target_path"])
    content_paths = (
        target,
        "Catalogs/GoldenItem.xml",
        "Configuration.xml",
        "CommonModules/A.xml",
        "CommonModules/B.xml",
    )
    pristine = {path: f"sha256:{'b' * 64}|size:1" for path in content_paths}

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("LUNA_CANARY_ROOT", str(run_root))
    _write_prepared_inputs(
        prepared_path,
        commit="c" * 40,
        profile="owner-real-cf",
        cf_sha256="d" * 64,
        task=task,
        content_paths=content_paths,
        pristine=pristine,
        extension_template=prepared_extension,
    )
    monkeypatch.setenv(
        "LUNA_CANARY_TASK_PREPARED_SHA256",
        hashlib.sha256(prepared_path.read_bytes()).hexdigest(),
    )

    loaded_task, loaded_paths, loaded_pristine, loaded_extension = _load_prepared_inputs(
        prepared_path,
        commit="c" * 40,
        profile="owner-real-cf",
        cf_sha256="d" * 64,
    )

    assert loaded_task == task
    assert loaded_paths == content_paths
    assert loaded_pristine == pristine
    assert loaded_extension == prepared_extension

    (extension_root / "Configuration.xml").write_text("<Changed/>", encoding="utf-8")
    with pytest.raises(RuntimeError, match="prepared extension template changed"):
        _load_prepared_inputs(
            prepared_path,
            commit="c" * 40,
            profile="owner-real-cf",
            cf_sha256="d" * 64,
        )


def test_managed_form_candidate_scan_caches_parent_default_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, str, str]] = []

    def resolve_default(
        object_path: Path,
        *,
        object_type: str,
        object_name: str,
    ) -> str | None:
        calls.append((object_path, object_type, object_name))
        return "ObjectForm"

    monkeypatch.setattr(luna_form_task, "_explicit_default_form", resolve_default)
    source = SimpleNamespace(
        root=tmp_path,
        files=(
            SimpleNamespace(
                relative="Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml",
                size=128,
            ),
            SimpleNamespace(
                relative="Catalogs/GoldenItem/Forms/OtherForm/Ext/Form.xml",
                size=64,
            ),
        ),
    )

    scan = luna_form_task._candidate_requests(cast(Any, source))

    assert scan.form_files == 2
    assert scan.parent_objects == 1
    assert scan.explicit_defaults == 1
    assert len(scan.candidates) == 1
    assert scan.candidates[0][1] == "Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"
    assert len(calls) == 1
    assert calls[0][1:] == ("Catalog", "GoldenItem")


def test_managed_form_canary_builds_semantic_non_write_text_plan() -> None:
    task = _task()
    request = form_request_from_task(task)
    state, plan = build_form_plan(task, now=NOW)

    assert request.control_name == FORM_CANARY_CONTROL
    assert plan.change_class is PlanChangeClass.FORM
    assert state.plan_revisions[-1].plan_id == plan.plan_id
    assert all(
        CapabilityName.WRITE_TEXT not in step.capabilities for step in plan.implementation_steps
    )
    assert CapabilityName.UPDATE_DATABASE not in plan.required_capabilities
    assert any(step.capability is CapabilityName.RUN_TEST for step in plan.verification_steps)


def test_final_review_ignores_omitted_uncited_supporting_history() -> None:
    _, plan = build_form_plan(_task(), now=NOW)
    evidence_ids = ("form-evidence", *(f"historical-{index}" for index in range(12)))
    state = _state_with_discovery_evidence(evidence_ids)

    selected, cited_truncated = _select_review_supporting_evidence(state, plan)

    assert cited_truncated is False
    assert len(selected) == 8
    assert any(item.evidence_id == "form-evidence" for item in selected)
    assert all(item.evidence_id != "historical-0" for item in selected)


def test_final_review_keeps_current_form_tool_receipt_as_bounded_support() -> None:
    _, plan = build_form_plan(_task(), now=NOW)
    state = cast(
        TaskState,
        SimpleNamespace(
            evidence=(
                SimpleNamespace(
                    evidence_id="form-evidence",
                    source="agent.discovery.source",
                ),
                SimpleNamespace(
                    evidence_id="form-edit-receipt",
                    source="FormTools.add_bound_input_field",
                ),
                SimpleNamespace(
                    evidence_id="unrelated-diff",
                    source="workspace.diff",
                ),
            ),
            plan_revisions=(),
        ),
    )

    selected, cited_truncated = _select_review_supporting_evidence(state, plan)
    selected_ids = {item.evidence_id for item in selected}

    assert cited_truncated is False
    assert "form-evidence" in selected_ids
    assert "form-edit-receipt" in selected_ids
    assert "unrelated-diff" not in selected_ids


def test_final_review_keeps_extension_form_materializer_provenance() -> None:
    _, plan = build_form_plan(_task(), now=NOW)
    state = cast(
        TaskState,
        SimpleNamespace(
            evidence=(
                SimpleNamespace(
                    evidence_id="form-evidence",
                    source="agent.discovery.source",
                ),
                SimpleNamespace(
                    evidence_id=(
                        "attempt:dump:native:1:extension-form-materializer:0123456789abcdef"
                    ),
                    source="OneCTools.dump_objects",
                ),
            ),
            plan_revisions=(),
        ),
    )

    selected, cited_truncated = _select_review_supporting_evidence(state, plan)
    selected_ids = {item.evidence_id for item in selected}

    assert cited_truncated is False
    assert any("extension-form-materializer:" in item for item in selected_ids)


def test_final_review_materializer_provenance_survives_supplemental_overflow() -> None:
    _, plan = build_form_plan(_task(), now=NOW)
    evidence = [
        SimpleNamespace(
            evidence_id="form-evidence",
            source="agent.discovery.source",
        ),
        SimpleNamespace(
            evidence_id="attempt:dump:native:1:extension-form-materializer:0123456789abcdef",
            source="OneCTools.dump_objects",
        ),
    ]
    evidence.extend(
        SimpleNamespace(
            evidence_id=f"form-tool-{index}",
            source="FormTools.attest_bound_input_field",
        )
        for index in range(12)
    )
    state = cast(
        TaskState,
        SimpleNamespace(
            evidence=tuple(evidence),
            plan_revisions=(),
        ),
    )

    selected, cited_truncated = _select_review_supporting_evidence(state, plan)
    selected_ids = {item.evidence_id for item in selected}

    assert cited_truncated is False
    assert "form-evidence" in selected_ids
    assert any("extension-form-materializer:" in item for item in selected_ids)
    assert len(selected) == 8


def test_form_review_compaction_is_exactly_bounded_to_target_extension() -> None:
    _, plan = build_form_plan(_task(), now=NOW)

    compact = _compact_form_review_scope(plan, "extension")

    assert compact is not None
    allowed, form_path, module_path = compact
    assert form_path == "extension/Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"
    assert module_path == "extension/Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form/Module.bsl"
    assert allowed == {
        "extension/Configuration.xml",
        "extension/Catalogs/GoldenItem.xml",
        "extension/Catalogs/GoldenItem/Forms/ObjectForm.xml",
        form_path,
        module_path,
    }
    assert "extension/Unrelated.xml" not in allowed
    assert _compact_form_review_scope(plan, "base_configuration") is None


def test_compact_form_adoption_evidence_binds_scope_to_materializer() -> None:
    form_path = "extension/Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"
    module_path = "extension/Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form/Module.bsl"
    materializer = EvidenceRef(
        "attempt:dump:native:1:extension-form-materializer:abcdef",
        EvidenceKind.IMPLEMENTATION,
        "OneCTools.dump_objects",
        NOW,
        "other evidence from dump_objects; sha256=" + "a" * 64,
        artifact_ref="Nikolay-Shirokov/cc-1c-skills@revision:scripts/cfe-borrow.ps1",
        attempt_id="attempt",
        operation_id="dump",
    )

    payload = _compact_form_adoption_payload(
        (
            "extension/Configuration.xml",
            "extension/Catalogs/GoldenItem.xml",
            "extension/Catalogs/GoldenItem/Forms/ObjectForm.xml",
            form_path,
            module_path,
        ),
        form_path,
        module_path,
        (materializer,),
    )

    assert payload["logical_form_path"] == form_path
    assert payload["base_configuration_unchanged"] is True
    assert payload["form_module"] == {
        "path": module_path,
        "changed": True,
        "semantically_empty_if_changed": True,
    }
    scaffold = payload["changed_scaffold_paths"]
    assert isinstance(scaffold, list)
    assert form_path not in scaffold
    assert module_path in scaffold
    assert payload["materializer"] == [
        {
            "evidence_id": materializer.evidence_id,
            "source": materializer.source,
            "artifact_ref": materializer.artifact_ref,
            "summary_sha256": hashlib.sha256(materializer.summary.encode()).hexdigest(),
        }
    ]


def test_adoption_form_module_must_be_semantically_empty() -> None:
    assert is_semantically_empty_form_module(b"")
    assert is_semantically_empty_form_module(b"\xef\xbb\xbf\r\n \t")
    assert not is_semantically_empty_form_module(b"Procedure Unsafe()\nEndProcedure")
    assert not is_semantically_empty_form_module(b"\xff")


def test_final_review_path_shapes_redact_private_object_and_form_names() -> None:
    shapes = _safe_review_path_shapes(
        (
            "extension/Configuration.xml",
            "extension/Catalogs/PrivateCustomer/Forms/SecretCard/Ext/Form.xml",
            "extension/Catalogs/PrivateCustomer/Forms/SecretCard/Ext/Module.bsl",
            "base_configuration/Catalogs/PrivateCustomer.xml",
            "extension/PrivateRoot.xml",
        )
    )

    assert "PrivateCustomer" not in shapes
    assert "SecretCard" not in shapes
    assert "extension/Catalogs/<object>/Forms/<form>/Ext/Form.xml" in shapes
    assert "extension/Catalogs/<object>/Forms/<form>/Ext/Module.bsl" in shapes
    assert "base_configuration/Catalogs/<object>.xml" in shapes
    assert "extension/<other-xml>" in shapes


def test_final_review_turn_observer_emits_only_safe_shape() -> None:
    source = (
        Path(__file__).resolve().parents[1] / "instrumentation.py"
    ).read_text(encoding="utf-8")

    assert "Realistic final review turn:" in source
    observer_source = source[
        source.index("class _FinalReviewModelObserver") : source.index(
            "def _instrument_final_review"
        )
    ]
    assert "arguments_json" not in observer_source
    assert "structured_output_json" in observer_source
    assert 'decoded.get("decision")' in source


def test_final_review_block_reason_is_classified_without_model_text() -> None:
    reason = "failure_signature=" + "a" * 64 + "; final_review=model-specific blocked explanation"

    assert _safe_stage_reason(reason) == "final-review-blocked"
    assert _safe_final_review_reason("The adoption scaffold lacks materializer evidence.") in {
        "materializer",
        "adoption",
        "evidence-gap",
    }


def test_final_review_keeps_cited_support_overflow_fail_closed() -> None:
    _, base_plan = build_form_plan(_task(), now=NOW)
    cited = ("form-evidence", *(f"cited-{index}" for index in range(8)))
    plan = replace(base_plan, provenance_ids=cited)
    state = _state_with_discovery_evidence(cited)

    selected, cited_truncated = _select_review_supporting_evidence(state, plan)

    assert cited_truncated is True
    assert len(selected) == 8
    assert {item.evidence_id for item in selected}.issubset(set(cited))


def test_managed_form_canary_rejects_tampered_semantic_reference() -> None:
    task = _task()
    form = task["form"]
    assert isinstance(form, dict)
    form["resource_reference"] = "Catalog.GoldenItem.Form.OtherForm"

    with pytest.raises(ValueError, match="resource reference"):
        form_request_from_task(task)


def test_compact_form_review_policy_keeps_exact_hash_contract() -> None:
    runtime_text = (
        Path(__file__).resolve().parents[2] / "agent" / "final_review_runtime.py"
    ).read_text(encoding="utf-8")
    review_text = (Path(__file__).resolve().parents[2] / "agent" / "final_review.py").read_text(
        encoding="utf-8"
    )

    assert '"compact_form_review": True' in runtime_text
    assert '"patch_sha256"' in runtime_text
    assert '"workspace_diff_truncated"' in runtime_text
    assert '"representation_scope"' in runtime_text
    assert '"materializer_evidence_count"' in runtime_text
    assert '"empty_form_module_attested"' in runtime_text
    assert "set(changed_all).issubset(" in runtime_text
    assert "allowed_form_paths" in runtime_text
    assert "extension-form-materializer:" in runtime_text
    assert "compact_form_review=true" in review_text


def test_managed_form_budget_contract_is_bounded_without_paid_candidate_workflow() -> None:
    required_turns = PlannerBudget().max_model_turns + MAX_REVIEW_FOLLOW_UP_CALLS + 1
    assert FORM_CANARY_SECONDS == 1320.0
    assert FORM_CANARY_MAX_MODEL_TURNS >= required_turns
    assert FORM_CANARY_MAX_INPUT_TOKENS >= (
        FORM_CANARY_MAX_MODEL_TURNS * CANARY_INPUT_ALLOWANCE_PER_CALL
    )
    assert FORM_CANARY_MAX_OUTPUT_TOKENS >= (
        FORM_CANARY_MAX_MODEL_TURNS * CANARY_OUTPUT_ALLOWANCE_PER_CALL
    )

    workflow = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "realistic-luna-canary.yml"
    )
    assert workflow.exists()
    workflow_text = workflow.read_text(encoding="utf-8")
    assert "Run one real managed-form task with Luna" in workflow_text
    assert "Run deterministic managed-form Enterprise probe before paid broker" not in workflow_text
    assert "& python .\\scripts\\run_realistic_form_probe.py" not in workflow_text
    assert workflow_text.count("--prepared-input $env:LUNA_CANARY_TASK_PREPARED") == 1
    assert '$env:PAID_PROXY_MAX_LIFETIME_SECONDS = "1380"' in workflow_text
    assert "run-realistic-benchmark.py" not in workflow_text


@pytest.mark.asyncio
async def test_managed_form_instrumentation_resolves_runtime_wrappers() -> None:
    class FormTools:
        async def add_bound_input_field(self, *_args: object, **_kwargs: object) -> Any:
            return SimpleNamespace(succeeded=True, receipt=object())

    extension_form_tools = FormTools()
    base_form_tools = FormTools()
    extension_executor = SimpleNamespace(
        _form_tools=extension_form_tools,
        execute=lambda: None,
    )
    base_executor = SimpleNamespace(
        _form_tools=base_form_tools,
        execute=lambda: None,
    )
    routing = SimpleNamespace(
        _extension=SimpleNamespace(_form_executor=extension_executor),
        _base=SimpleNamespace(_form_executor=base_executor),
    )
    wrapped = SimpleNamespace(_inner=SimpleNamespace(_inner=routing))
    session = SimpleNamespace(runner=SimpleNamespace(_orchestrator=wrapped))
    counters: dict[str, int] = {}

    _instrument_form_edit(session, counters)
    result = await extension_form_tools.add_bound_input_field()
    await base_form_tools.add_bound_input_field()

    assert result.succeeded is True
    assert counters == {"form_edit_calls": 1, "form_edit_confirmed": 1}


def test_managed_form_gate_requires_semantic_edit_and_real_lifecycle() -> None:
    record = SimpleNamespace(
        dump_operations=2,
        load_operations=1,
        designer_operations=1,
        database_update_operations=1,
        enterprise_operations=1,
        full_configuration_round_trips=0,
    )

    assert _form_execution_passes(
        record,
        form_edit_confirmed=1,
        write_text_calls=0,
        enterprise_outcomes=["succeeded"],
    )
    assert not _form_execution_passes(
        record,
        form_edit_confirmed=0,
        write_text_calls=0,
        enterprise_outcomes=["succeeded"],
    )
    assert not _form_execution_passes(
        record,
        form_edit_confirmed=1,
        write_text_calls=1,
        enterprise_outcomes=["succeeded"],
    )
