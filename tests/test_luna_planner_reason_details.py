from __future__ import annotations

from tests.golden import _LUNA_PLANNER_ENTRYPOINTS, _planner_reason_detail_class


def _semantic(message: str) -> str:
    return f"planner semantic validation failed: {message}"


def test_luna_metadata_reason_details_are_value_free_and_specific() -> None:
    cases = {
        "metadata change_class requires exactly one typed metadata request": "metadata-request-count",
        "typed metadata requests require metadata change_class": "metadata-change-class",
        "typed metadata request requires configuration-change mutation class": "metadata-mutation-class",
        "typed metadata request must exactly match one mutating configuration target": "metadata-target-binding",
        "typed metadata target must be resolved to durable discovery evidence before execution": "metadata-target-evidence",
        "typed metadata request requires one exact dump-backed authoring step": "metadata-dump-step",
        "typed metadata request requires one exact partial-load implementation step": "metadata-partial-load-step",
        "metadata partial-load step must depend on the dump-backed authoring step": "metadata-load-dependency",
        "typed metadata request requires Designer and database acceptance criteria": "metadata-acceptance-criteria",
    }

    for reason, expected in cases.items():
        assert _planner_reason_detail_class(_semantic(reason)) == expected


def test_luna_form_reason_details_classify_missing_structured_acceptance() -> None:
    assert (
        _planner_reason_detail_class(
            _semantic("planned Enterprise verification requires structured acceptance")
        )
        == "acceptance-structured"
    )


def test_luna_form_reason_details_classify_missing_validated_form_intent() -> None:
    assert (
        _planner_reason_detail_class(
            _semantic("model-planned field input currently requires validated managed-form intent")
        )
        == "form-intent-missing"
    )


def test_luna_form_canary_installs_safe_planner_observer() -> None:
    assert "run_realistic_form_canary.py" in _LUNA_PLANNER_ENTRYPOINTS


def test_luna_general_reason_details_are_value_free_and_specific() -> None:
    cases = {
        "step 'private-step' mutates flag contradicts semantic capability effects": "step-effects",
        "step 'private-step' capability 'dump_objects' does not accept resource kind 'source-path'": "resource-capability",
        "criterion 'private-criterion' lacks matching verification": "criterion-verification-missing",
        "verification 'private-verification' kind does not match criterion 'private-criterion' verification kind": "criterion-verification-kind",
        "plan references a native provider/MCP tool outside the semantic capability contract": "native-tool-reference",
    }

    for reason, expected in cases.items():
        detail = _planner_reason_detail_class(_semantic(reason))
        assert detail == expected
        assert "private" not in detail


def test_luna_reason_detail_does_not_echo_model_values() -> None:
    secret = "SENSITIVE-MODEL-TARGET"
    reason = _semantic(
        "typed metadata request must exactly match one mutating configuration target " + secret
    )

    detail = _planner_reason_detail_class(reason)

    assert detail == "metadata-target-binding"
    assert secret not in detail
