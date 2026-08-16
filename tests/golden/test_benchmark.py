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
        planner_model_turns=2,
        model_input_tokens=100,
        model_output_tokens=50,
        model_total_tokens=150,
        model_cost_usd=None,
        changed_resources=("CommonModules/М/Ext/Module.bsl",),
        unrelated_change_count=unrelated,
        full_configuration_round_trips=0,
        dump_operations=1,
        load_operations=1,
        designer_operations=2,
        database_update_operations=0,
        enterprise_operations=0,
        wall_seconds=12.0,
        independent_verification_seconds=1.0,
        cleanup_succeeded=cleanup,
        human_interventions=0,
        protected_repository_intact=protected,
        failure_category=category,
        failure_reasons=() if verified else ("controlled failure",),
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
    assert all(gates.values())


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
    records = (
        _record("a"),
        _record("b", attempts=2, recovery=True),
    )
    report = build_report(
        product_commit="a" * 40,
        platform_version="8.3.27",
        pack_id="product-alpha-golden",
        pack_version="1.3.0",
        fixture_version="1.1.0",
        model={"provider": "openai-responses", "model": "test"},
        skill_revision="b" * 40,
        mcp_revision="c" * 40,
        controls={"max_attempts": 3},
        records=records,
    )

    json_path, text_path = persist_benchmark_report(tmp_path, report)

    assert report.passed
    assert '"passed":true' in json_path.read_text(encoding="utf-8")
    assert "Exit: PASS" in text_path.read_text(encoding="utf-8")


def test_workspace_grader_accepts_business_rule_and_rejects_wrong_literal() -> None:
    good = {
        "CommonModules/М/Ext/Module.bsl": (
            'Функция ЗначениеФикстуры() Экспорт\n'
            '\tВозврат "golden-business";\n'
            "КонецФункции\n"
        ).encode(),
    }
    bad = {
        "CommonModules/М/Ext/Module.bsl": (
            'Функция ЗначениеФикстуры() Экспорт\n'
            '\tВозврат "other";\n'
            "КонецФункции\n"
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
            "Функция КосвенноеЗначение() Экспорт\n"
            "\tВозврат М.ЗначениеФикстуры();\n"
            "КонецФункции\n"
        ).encode(),
    }
    duplicated = {
        "CommonModules/Второй/Ext/Module.bsl": (
            "Функция КосвенноеЗначение() Экспорт\n"
            '\tВозврат "baseline";\n'
            "КонецФункции\n"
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
