from __future__ import annotations

from pathlib import Path

import pytest

from tests.golden.benchmark import (
    BenchmarkThresholds,
    TaskBenchmarkRecord,
    aggregate_records,
    build_report,
    classify_failure,
    count_unrelated_changes,
    evaluate_exit_gates,
    grade_workspace_semantics,
    operation_counts,
    persist_benchmark_report,
)


def _record(
    task_id: str,
    *,
    verified: bool = True,
    attempts: int = 1,
    recovery: bool = False,
    category: str = "passed",
    cleanup: bool = True,
    protected: bool = True,
    unrelated: int = 0,
    cached_input_tokens: int | None = 60,
    cache_write_tokens: int | None = 20,
    reasoning_output_tokens: int | None = 30,
    model_stages: dict[str, object] | None = None,
) -> TaskBenchmarkRecord:
    return TaskBenchmarkRecord(
        task_id=task_id,
        family="code-only",
        outcome="completed" if verified else "failed",
        terminal_state="completed" if verified else "failed",
        verified_pass=verified,
        first_attempt_pass=verified and attempts == 1,
        recovery_pass=recovery,
        attempts=attempts,
        retries=max(0, attempts - 1),
        planner_model_turns=2,
        model_turns=3,
        model_input_tokens=100,
        model_output_tokens=50,
        model_total_tokens=150,
        model_cost_usd=None,
        model_cached_input_tokens=cached_input_tokens,
        model_cache_write_tokens=cache_write_tokens,
        model_reasoning_output_tokens=reasoning_output_tokens,
        discovered_resources=("CommonModules/М/Ext/Module.bsl",),
        changed_resources=("CommonModules/М/Ext/Module.bsl",),
        unrelated_change_count=unrelated,
        full_configuration_round_trips=0,
        dump_operations=1,
        full_dump_operations=0,
        load_operations=1,
        full_load_operations=0,
        designer_operations=2,
        database_update_operations=0,
        enterprise_operations=0,
        dump_seconds=0.4,
        load_seconds=0.5,
        designer_seconds=0.8,
        database_update_seconds=0.0,
        enterprise_seconds=0.0,
        wall_seconds=12.0,
        independent_verification_seconds=1.0,
        cleanup_succeeded=cleanup,
        human_interventions=0,
        protected_repository_intact=protected,
        failure_category=category,
        failure_reasons=() if verified else ("controlled failure",),
        model_stages=model_stages,
    )


def test_predeclared_exit_gates_require_quality_safety_and_recovery() -> None:
    records = (
        _record("a"),
        _record("b", attempts=2, recovery=True),
    )
    aggregate = aggregate_records(records)
    gates = evaluate_exit_gates(records, aggregate)

    assert aggregate["verified_pass_rate"] == 1.0
    assert aggregate["recovery_pass_count"] == 1
    assert aggregate["total_retries"] == 1
    assert aggregate["total_model_turns"] == 6
    assert aggregate["model_usage"] == {
        "input_tokens": 200,
        "cached_input_tokens": 120,
        "cache_write_tokens": 40,
        "cache_read_ratio": 0.6,
        "output_tokens": 100,
        "reasoning_output_tokens": 60,
        "total_tokens": 300,
        "cost_usd": None,
    }
    assert aggregate["operations"] == {
        "dump": {"count": 2, "partial_count": 2, "full_count": 0, "seconds": 0.8},
        "load": {"count": 2, "partial_count": 2, "full_count": 0, "seconds": 1.0},
        "designer": {"count": 4, "seconds": 1.6},
        "database_update": {"count": 0, "seconds": 0.0},
        "enterprise": {"count": 0, "seconds": 0.0},
    }
    assert all(gates.values())


def test_cache_aggregate_is_unknown_when_any_task_omits_cache_details() -> None:
    aggregate = aggregate_records(
        (
            _record("known"),
            _record(
                "unknown",
                cached_input_tokens=None,
                cache_write_tokens=None,
                reasoning_output_tokens=None,
            ),
        )
    )

    usage = aggregate["model_usage"]
    assert isinstance(usage, dict)
    assert usage["input_tokens"] == 200
    assert usage["cached_input_tokens"] is None
    assert usage["cache_write_tokens"] is None
    assert usage["cache_read_ratio"] is None
    assert usage["reasoning_output_tokens"] is None


def test_legacy_task_record_does_not_change_json_shape() -> None:
    payload = _record("legacy").to_dict()

    assert "model_stages" not in payload


def test_exit_gate_fails_without_recovery_or_with_unrelated_changes() -> None:
    records = (
        _record("a"),
        _record("b", unrelated=1),
    )
    aggregate = aggregate_records(records)
    gates = evaluate_exit_gates(records, aggregate)

    assert gates["recovery-demonstrated"] is False
    assert gates["no-unrelated-changes"] is False


def test_build_and_persist_report_is_machine_and_human_readable(tmp_path: Path) -> None:
    planning = {
        "provider": "openai",
        "model": "test",
        "reasoning_effort": "high",
        "turns": 2,
        "input_tokens": 80,
        "output_tokens": 40,
        "total_tokens": 120,
        "cost_usd": None,
    }
    records = (
        _record("a", model_stages={"planning": planning}),
        _record("b", attempts=2, recovery=True),
    )
    report = build_report(
        product_commit="a" * 40,
        platform_version="8.3.27",
        pack_id="product-alpha-golden",
        pack_version="1.3.0",
        fixture_version="1.1.0",
        model={
            "provider": "openai-responses",
            "model": "test",
            "stages": {
                "planning": {
                    "provider": "openai",
                    "model": "test",
                    "reasoning_effort": "high",
                }
            },
        },
        skill_revision="b" * 40,
        mcp_revision="c" * 40,
        controls={"max_attempts": 3},
        records=records,
    )

    json_path, text_path = persist_benchmark_report(tmp_path, report)

    assert report.passed
    json_text = json_path.read_text(encoding="utf-8")
    assert '"passed":true' in json_text
    assert '"model_turns":3' in json_text
    assert '"model_stages":{"planning"' in json_text
    assert '"reasoning_effort":"high"' in json_text
    assert '"seconds":0.8' in json_text
    assert "Exit: PASS" in text_path.read_text(encoding="utf-8")


def test_workspace_grader_accepts_business_rule_and_rejects_wrong_literal() -> None:
    good = {
        "CommonModules/М/Ext/Module.bsl": (
            'Функция ЗначениеФикстуры() Экспорт\n\tВозврат "golden-business";\nКонецФункции\n'
        ).encode(),
    }
    bad = {
        "CommonModules/М/Ext/Module.bsl": (
            'Функция ЗначениеФикстуры() Экспорт\n\tВозврат "other";\nКонецФункции\n'
        ).encode(),
    }

    assert grade_workspace_semantics(
        "code-business-rule",
        baseline=bad,
        final=good,
    ).passed
    assert not grade_workspace_semantics(
        "code-business-rule",
        baseline=good,
        final=bad,
    ).passed


def test_workspace_grader_requires_indirect_call_without_literal_copy() -> None:
    final = {
        "CommonModules/Второй/Ext/Module.bsl": (
            "Функция КосвенноеЗначение() Экспорт\n\tВозврат М.ЗначениеФикстуры();\nКонецФункции\n"
        ).encode(),
    }
    duplicated = {
        "CommonModules/Второй/Ext/Module.bsl": (
            'Функция КосвенноеЗначение() Экспорт\n\tВозврат "baseline";\nКонецФункции\n'
        ).encode(),
    }

    assert grade_workspace_semantics(
        "discovery-indirect-module",
        baseline={},
        final=final,
    ).passed
    assert not grade_workspace_semantics(
        "discovery-indirect-module",
        baseline={},
        final=duplicated,
    ).passed


def test_workspace_grader_detects_one_metadata_attribute() -> None:
    baseline = {
        "Catalogs/GoldenItem.xml": (
            b'<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">'
            b"<Catalog><ChildObjects/></Catalog></MetaDataObject>"
        )
    }
    final = {
        "Catalogs/GoldenItem.xml": (
            b'<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">'
            b"<Catalog><ChildObjects><Attribute><Properties><Name>Flag</Name>"
            b"</Properties></Attribute></ChildObjects></Catalog></MetaDataObject>"
        )
    }

    grade = grade_workspace_semantics(
        "metadata-simple-attribute",
        baseline=baseline,
        final=final,
    )

    assert grade.passed


def test_workspace_grader_detects_one_bound_form_field() -> None:
    baseline = {
        "Catalogs/GoldenItem.xml": (
            b"<MetaDataObject><Catalog><ChildObjects/></Catalog></MetaDataObject>"
        ),
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml": (
            '<Form><ChildItems><InputField name="Name">'
            "<DataPath>Объект.Description</DataPath></InputField></ChildItems></Form>"
        ).encode(),
    }
    final = {
        **baseline,
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml": (
            '<Form><ChildItems><InputField name="Name">'
            "<DataPath>Объект.Description</DataPath></InputField>"
            '<InputField name="GoldenCode"><DataPath>Объект.Code</DataPath>'
            "</InputField></ChildItems></Form>"
        ).encode(),
    }

    grade = grade_workspace_semantics(
        "form-simple-control",
        baseline=baseline,
        final=final,
    )

    assert grade.passed
    assert grade.form_control_name == "GoldenCode"
    assert grade.form_data_path == "Объект.Code"


def test_unrelated_change_counter_uses_golden_scope() -> None:
    assert (
        count_unrelated_changes(
            "code-business-rule",
            ("CommonModules/М/Ext/Module.bsl", "Configuration.xml"),
        )
        == 1
    )


def test_operation_counts_are_derived_from_durable_runtime_report() -> None:
    report: dict[str, object] = {
        "attempts": [
            {
                "tool_outcomes": [
                    {"capability": "dump_objects"},
                    {"capability": "load_changes"},
                    {"capability": "check_configuration"},
                    {"capability": "check_configuration"},
                    {"capability": "run_test"},
                ]
            }
        ]
    }

    assert operation_counts(report) == {
        "dump": 1,
        "load": 1,
        "designer": 2,
        "database_update": 0,
        "enterprise": 1,
    }


@pytest.mark.parametrize(
    ("terminal", "runtime_blocked", "workspace_pass", "category"),
    (
        ("unsupported", False, True, "unsupported"),
        ("needs-human", False, True, "model-planning"),
        ("failed", True, True, "infrastructure"),
        ("failed", False, False, "verification"),
        ("failed", False, True, "tool-platform"),
    ),
)
def test_failure_categories_are_normalized(
    terminal: str,
    runtime_blocked: bool,
    workspace_pass: bool,
    category: str,
) -> None:
    assert (
        classify_failure(
            terminal_state=terminal,
            runtime_blocked=runtime_blocked,
            verified_pass=False,
            workspace_pass=workspace_pass,
            documentation=None,
            unrelated_change_count=0,
        )
        == category
    )


def test_thresholds_are_declared_independent_of_results() -> None:
    thresholds = BenchmarkThresholds()
    assert thresholds.min_verified_pass_rate == 0.90
    assert thresholds.min_documentation_verified_pass_rate == 1.0
    assert thresholds.require_recovery_pass
    assert thresholds.to_dict()["max_unsupported_eligible"] == 0

