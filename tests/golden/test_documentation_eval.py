from __future__ import annotations

import hashlib
from copy import deepcopy
from typing import Any, cast

import pytest

from tests.golden.documentation import (
    aggregate_documentation_metrics,
    grade_documentation_eval,
    validate_documentation_pack,
)
from tests.golden.documentation_capture import (
    capture_documentation_run,
    documentation_evidence_id,
)
from tests.golden.pack import GoldenPackError, load_oracles, load_tasks
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)

VERSION = "8.3.27"
TASK = "docs-string-prefix-api"
ITS_LOCATOR = "https://its.1c.ru/db/v8327doc/content/1000"
ONEC_DN_LOCATOR = "https://1c-dn.com/library/1c_enterprise_documentation/"


def _evidence(
    *,
    source: str = "its.1c.ru",
    version: str = VERSION,
    locator: str = ITS_LOCATOR,
    marker: str = "СтрНачинаетсяС",
    consumed_by: list[str] | None = None,
) -> dict[str, object]:
    text = f"Official platform reference for {marker} and prefix semantics."
    return {
        "evidence_id": "docs-1",
        "source": source,
        "requested_version": version,
        "resolved_version": version,
        "canonical_locator": locator,
        "title": "String functions",
        "section": marker,
        "text": text,
        "retrieved_at": "2026-08-15T12:00:00+00:00",
        "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "consumed_by": ["plan:implementation-1"] if consumed_by is None else consumed_by,
    }


def _run(
    *,
    functional_pass: bool = True,
    requested: bool = True,
    requested_version: str = VERSION,
    status: str = "succeeded",
    message: str = "",
    evidence: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "task_id": TASK,
        "functional_pass": functional_pass,
        "documentation": {
            "requested": requested,
            "requested_version": requested_version,
            "status": status,
            "message": message,
            "evidence": [_evidence()] if evidence is None else evidence,
        },
    }


def test_documentation_pack_declares_three_supported_hidden_eval_scenarios() -> None:
    report = validate_documentation_pack()

    assert report["platform_version"] == VERSION
    assert report["documentation_task_count"] == 3
    assert set(cast(list[str], report["documentation_task_ids"])) == {
        "docs-string-prefix-api",
        "docs-value-filled-api",
        "docs-string-find-api",
    }
    assert cast(int, report["wrong_version_trap_count"]) >= 1

    public_tasks = [item for item in load_tasks() if item.get("documentation_required") is True]
    for task in public_tasks:
        request = cast(str, task["request"]).casefold()
        assert "its.1c.ru" not in request
        assert "1c-dn.com" not in request
        assert "v8327doc" not in request


def test_exact_version_official_evidence_consumed_by_plan_passes() -> None:
    grade = grade_documentation_eval(TASK, _run())

    assert grade.functional_pass
    assert grade.documentation_requested
    assert grade.documentation_retrieved
    assert grade.correct_version_retrieved
    assert grade.documentation_consumed
    assert grade.documentation_evidence_pass
    assert grade.verified_pass
    assert grade.category == "passed"
    assert grade.accepted_evidence_ids == ("docs-1",)


def test_normalized_issue_51_result_capture_feeds_the_same_offline_grader() -> None:
    text = "Official reference for СтрНачинаетсяС prefix semantics."
    snippet = DocumentationSnippet(
        title="String functions",
        section="СтрНачинаетсяС",
        text=text,
        canonical_locator=ITS_LOCATOR,
        source=DocumentationSource.ITS,
        requested_version=VERSION,
        resolved_version=VERSION,
        retrieved_at="2026-08-15T12:00:00+00:00",
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )
    result = DocumentationResult(DocumentationStatus.SUCCEEDED, VERSION, (snippet,))
    evidence_id = documentation_evidence_id(snippet)
    run = capture_documentation_run(
        TASK,
        functional_pass=True,
        result=result,
        consumed_by={evidence_id: ("repair:attempt-2",)},
    )

    grade = grade_documentation_eval(TASK, run)

    assert grade.verified_pass
    assert grade.accepted_evidence_ids == (evidence_id,)


def test_wrong_version_trap_rejects_otherwise_relevant_official_evidence() -> None:
    wrong = _evidence(
        version="8.3.13",
        locator="https://its.1c.ru/db/v8313doc/content/1000",
    )

    grade = grade_documentation_eval(TASK, _run(evidence=[wrong]))

    assert grade.functional_pass
    assert grade.wrong_version_rejected
    assert not grade.correct_version_retrieved
    assert not grade.documentation_evidence_pass
    assert not grade.verified_pass
    assert grade.category == "documentation-failed"


def test_missing_run_requested_version_is_a_documentation_failure() -> None:
    run = _run(status="source-unavailable", evidence=[])
    documentation = cast(dict[str, object], run["documentation"])
    documentation.pop("requested_version")

    grade = grade_documentation_eval(TASK, run)

    assert grade.category == "documentation-failed"
    assert not grade.documentation_evidence_pass
    assert any("requested-version provenance" in reason for reason in grade.reasons)


def test_failed_retrieval_preserves_wrong_requested_version_and_is_not_unavailable() -> None:
    result = DocumentationResult(DocumentationStatus.VERSION_UNAVAILABLE, "8.3.13")
    run = capture_documentation_run(TASK, functional_pass=True, result=result)
    documentation = cast(dict[str, object], run["documentation"])

    grade = grade_documentation_eval(TASK, run)
    metrics = aggregate_documentation_metrics((grade,))

    assert documentation["requested_version"] == "8.3.13"
    assert grade.wrong_version_rejected
    assert grade.category == "documentation-failed"
    assert not grade.documentation_evidence_pass
    assert metrics["unsupported_or_unavailable_count"] == 0


def test_provider_wrong_version_failure_preserves_diagnostic_and_counts_rejection() -> None:
    diagnostic = "official page resolved to platform 8.3.13, not requested 8.3.27"
    result = DocumentationResult(
        DocumentationStatus.VERSION_UNAVAILABLE,
        VERSION,
        message=diagnostic,
    )
    run = capture_documentation_run(TASK, functional_pass=True, result=result)
    documentation = cast(dict[str, object], run["documentation"])

    grade = grade_documentation_eval(TASK, run)
    metrics = aggregate_documentation_metrics((grade,))

    assert documentation["message"] == diagnostic
    assert grade.category == "documentation-unavailable"
    assert grade.wrong_version_rejected
    assert not grade.documentation_evidence_pass
    assert any(diagnostic in reason for reason in grade.reasons)
    assert metrics["wrong_version_rejection_count"] == 1
    assert metrics["unsupported_or_unavailable_count"] == 1


def test_unofficial_skill_or_model_memory_cannot_satisfy_documentation_oracle() -> None:
    unofficial = _evidence(
        source="cc-1c-skills",
        locator="https://github.com/example/skill",
    )

    grade = grade_documentation_eval(TASK, _run(evidence=[unofficial]))
    memory_only = grade_documentation_eval(
        TASK,
        _run(requested=False, status="no-result", evidence=[]),
    )

    assert grade.unofficial_source_rejected
    assert not grade.documentation_evidence_pass
    assert not memory_only.documentation_evidence_pass
    assert not memory_only.verified_pass
    assert memory_only.category == "documentation-failed"
    assert aggregate_documentation_metrics((memory_only,))["unsupported_or_unavailable_count"] == 0


@pytest.mark.parametrize("missing", ("retrieved_at", "content_sha256", "consumed_by"))
def test_missing_provenance_or_consumption_is_rejected(missing: str) -> None:
    evidence = _evidence()
    evidence.pop(missing)

    grade = grade_documentation_eval(TASK, _run(evidence=[evidence]))

    assert not grade.documentation_evidence_pass
    assert not grade.verified_pass
    assert grade.rejected_evidence_ids == ("docs-1",)


@pytest.mark.parametrize("invalid_id", (None, "", "   ", 123))
def test_missing_or_malformed_evidence_id_is_rejected(invalid_id: object) -> None:
    evidence = _evidence()
    if invalid_id is None:
        evidence.pop("evidence_id")
    else:
        evidence["evidence_id"] = invalid_id

    grade = grade_documentation_eval(TASK, _run(evidence=[evidence]))

    assert not grade.documentation_evidence_pass
    assert not grade.verified_pass
    assert grade.accepted_evidence_ids == ()
    assert grade.rejected_evidence_ids == ("invalid-entry-1",)
    assert any("evidence_id" in reason for reason in grade.reasons)


def test_submitted_digest_must_match_exact_evidence_text() -> None:
    evidence = _evidence()
    evidence["content_sha256"] = "0" * 64

    grade = grade_documentation_eval(TASK, _run(evidence=[evidence]))

    assert not grade.documentation_evidence_pass
    assert grade.rejected_evidence_ids == ("docs-1",)
    assert any("does not match" in reason for reason in grade.reasons)


def test_consumption_prefix_requires_nonempty_context_identifier() -> None:
    evidence = _evidence(consumed_by=["plan:"])

    grade = grade_documentation_eval(TASK, _run(evidence=[evidence]))

    assert not grade.documentation_consumed
    assert not grade.documentation_evidence_pass
    assert grade.rejected_evidence_ids == ("docs-1",)


def test_generic_semantic_word_without_api_identifier_is_rejected() -> None:
    evidence = _evidence(marker="prefix")

    grade = grade_documentation_eval(TASK, _run(evidence=[evidence]))

    assert not grade.correct_version_retrieved
    assert not grade.documentation_evidence_pass
    assert grade.rejected_evidence_ids == ("docs-1",)


def test_official_documentation_unavailable_is_separate_from_functional_result() -> None:
    grade = grade_documentation_eval(
        TASK,
        _run(status="source-unavailable", evidence=[]),
    )

    assert grade.functional_pass
    assert grade.documentation_status.value == "source-unavailable"
    assert grade.category == "documentation-unavailable"
    assert not grade.documentation_retrieved
    assert not grade.documentation_evidence_pass
    assert not grade.verified_pass


def test_valid_alternate_official_locator_is_accepted_without_canonical_url_oracle() -> None:
    alternate = _evidence(
        source="1c-dn.com",
        locator=ONEC_DN_LOCATOR,
        marker="StrStartsWith",
    )

    grade = grade_documentation_eval(TASK, _run(evidence=[alternate]))

    assert grade.documentation_evidence_pass
    assert grade.verified_pass
    assert grade.accepted_evidence_ids == ("docs-1",)


def test_functional_failure_remains_separate_when_documentation_evidence_passes() -> None:
    grade = grade_documentation_eval(TASK, _run(functional_pass=False))

    assert grade.documentation_evidence_pass
    assert not grade.functional_pass
    assert not grade.verified_pass
    assert grade.category == "functional-failed"


def test_metrics_report_documentation_specific_rates_and_rejections() -> None:
    passed = grade_documentation_eval(TASK, _run())
    wrong = grade_documentation_eval(
        TASK,
        _run(
            evidence=[
                _evidence(
                    version="8.3.13",
                    locator="https://its.1c.ru/db/v8313doc/content/1000",
                )
            ]
        ),
    )
    unavailable = grade_documentation_eval(
        TASK,
        _run(status="version-unavailable", evidence=[]),
    )

    metrics = aggregate_documentation_metrics((passed, wrong, unavailable))

    assert metrics["documentation_required_count"] == 3
    assert metrics["verified_pass_count"] == 1
    assert metrics["verified_pass_rate"] == pytest.approx(1 / 3)
    assert metrics["functional_pass_rate"] == 1.0
    assert metrics["documentation_evidence_pass_rate"] == pytest.approx(1 / 3)
    assert metrics["correct_version_retrieval_rate"] == pytest.approx(1 / 3)
    assert metrics["unsupported_or_unavailable_count"] == 1
    assert metrics["wrong_version_rejection_count"] == 1


def test_hidden_oracle_contract_rejects_public_or_wrong_version_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = [deepcopy(item) for item in load_tasks()]
    target = next(item for item in tasks if item["task_id"] == TASK)
    target["request"] = cast(str, target["request"]) + " Открой its.1c.ru/db/v8327doc."
    monkeypatch.setattr("tests.golden.documentation.pack.load_tasks", lambda: tuple(tasks))

    with pytest.raises(GoldenPackError, match="leaks hidden"):
        validate_documentation_pack()

    monkeypatch.undo()
    oracles: list[dict[str, Any]] = [deepcopy(item) for item in load_oracles()]
    target_oracle = next(item for item in oracles if item["task_id"] == TASK)
    documentation = cast(dict[str, Any], target_oracle["documentation_evidence"])
    documentation["requested_version"] = "8.3.26"
    monkeypatch.setattr("tests.golden.documentation.pack.load_oracles", lambda: tuple(oracles))

    with pytest.raises(GoldenPackError, match="disagrees with configured platform"):
        validate_documentation_pack()
