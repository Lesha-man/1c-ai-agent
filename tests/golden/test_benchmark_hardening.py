from __future__ import annotations

from tests.golden.benchmark import grade_workspace_semantics

MODULE = "CommonModules/\u041c/Ext/Module.bsl"
SECOND = "CommonModules/\u0412\u0442\u043e\u0440\u043e\u0439/Ext/Module.bsl"
METADATA = "Catalogs/GoldenItem.xml"
FORM = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"

FUNC = "\u0424\u0443\u043d\u043a\u0446\u0438\u044f"
EXPORT = "\u042d\u043a\u0441\u043f\u043e\u0440\u0442"
END_FUNC = "\u041a\u043e\u043d\u0435\u0446\u0424\u0443\u043d\u043a\u0446\u0438\u0438"
RETURN = "\u0412\u043e\u0437\u0432\u0440\u0430\u0442"
VALUE_FN = "\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435\u0424\u0438\u043a\u0441\u0442\u0443\u0440\u044b"
OTHER_FN = "\u0421\u043e\u0441\u0435\u0434\u043d\u044f\u044f"
INDIRECT_FN = "\u041a\u043e\u0441\u0432\u0435\u043d\u043d\u043e\u0435\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435"
DOC_FN = "\u0418\u043c\u0435\u0435\u0442\u041f\u0440\u0435\u0444\u0438\u043a\u0441"
DOC_FIND_FN = "\u041d\u0430\u0439\u0442\u0438\u0424\u0440\u0430\u0433\u043c\u0435\u043d\u0442"
STR_STARTS = "\u0421\u0442\u0440\u041d\u0430\u0447\u0438\u043d\u0430\u0435\u0442\u0441\u044f"
STR_FIND = "\u0421\u0442\u0440\u041d\u0430\u0439\u0442\u0438"
STR_PARAM = "\u0421\u0442\u0440\u043e\u043a\u0430"
PREFIX_PARAM = "\u041f\u0440\u0435\u0444\u0438\u043a\u0441"
FRAGMENT_PARAM = "\u0424\u0440\u0430\u0433\u043c\u0435\u043d\u0442"
OBJECT = "\u041e\u0431\u044a\u0435\u043a\u0442"
M_NAME = "\u041c"


def _module(*functions: str) -> bytes:
    return ("\n\n".join(functions) + "\n").encode("utf-8")


def _fn(name: str, body: str, params: str = "") -> str:
    return f"{FUNC} {name}({params}) {EXPORT}\n\t{body}\n{END_FUNC}"


def test_business_rule_rejects_unrelated_function_change() -> None:
    baseline = {
        MODULE: _module(
            _fn(VALUE_FN, f'{RETURN} "baseline";'),
            _fn(OTHER_FN, f"{RETURN} 1;"),
        )
    }
    final = {
        MODULE: _module(
            _fn(VALUE_FN, f'{RETURN} "golden-business";'),
            _fn(OTHER_FN, f"{RETURN} 2;"),
        )
    }

    grade = grade_workspace_semantics(
        "code-business-rule",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed
    assert f"outside {VALUE_FN} changed" in " | ".join(grade.reasons)


def test_existing_literal_function_signature_must_be_preserved() -> None:
    baseline = {MODULE: _module(_fn(VALUE_FN, f'{RETURN} "baseline";'))}

    for task_id, expected in (
        ("code-business-rule", "golden-business"),
        ("retry-enterprise-failure", "golden-enterprise"),
    ):
        final = {
            MODULE: _module(
                _fn(
                    VALUE_FN,
                    f'{RETURN} "{expected}";',
                    "ОбязательныйПараметр",
                )
            )
        }
        grade = grade_workspace_semantics(
            task_id,
            baseline=baseline,
            final=final,
        )

        assert not grade.passed
        assert f"{VALUE_FN} signature changed" in grade.reasons


def test_indirect_dependency_rejects_local_substitute() -> None:
    baseline = {MODULE: _module(_fn(VALUE_FN, f'{RETURN} "baseline";')), SECOND: b""}
    final = {
        SECOND: _module(
            _fn(VALUE_FN, f'{RETURN} "other";'),
            _fn(INDIRECT_FN, f"{RETURN} {VALUE_FN}();"),
        )
    }

    grade = grade_workspace_semantics(
        "discovery-indirect-module",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed


def test_documented_api_marker_in_dead_code_does_not_pass() -> None:
    baseline = {MODULE: _module(_fn(VALUE_FN, f'{RETURN} "baseline";'))}
    final = {
        MODULE: _module(
            _fn(VALUE_FN, f'{RETURN} "baseline";'),
            _fn(
                DOC_FN,
                f"{STR_STARTS}({STR_PARAM}, {PREFIX_PARAM});\n\t{RETURN} True;",
                f"{STR_PARAM}, {PREFIX_PARAM}",
            ),
        )
    }

    grade = grade_workspace_semantics(
        "docs-string-prefix-api",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed


def test_documented_api_direct_return_of_parameters_passes() -> None:
    baseline = {MODULE: _module(_fn(VALUE_FN, f'{RETURN} "baseline";'))}
    final = {
        MODULE: _module(
            _fn(VALUE_FN, f'{RETURN} "baseline";'),
            _fn(
                DOC_FIND_FN,
                f"{RETURN} {STR_FIND}({STR_PARAM}, {FRAGMENT_PARAM});",
                f"{STR_PARAM}, {FRAGMENT_PARAM}",
            ),
        )
    }

    assert grade_workspace_semantics(
        "docs-string-find-api",
        baseline=baseline,
        final=final,
    ).passed


def test_metadata_attribute_rejects_unrelated_catalog_rewrite() -> None:
    baseline = {
        METADATA: (
            b"<MetaDataObject><Catalog><Properties><Synonym>Before</Synonym></Properties>"
            b"<ChildObjects/></Catalog></MetaDataObject>"
        )
    }
    final = {
        METADATA: (
            b"<MetaDataObject><Catalog><Properties><Synonym>After</Synonym></Properties>"
            b"<ChildObjects><Attribute><Properties><Name>Flag</Name></Properties>"
            b"</Attribute></ChildObjects></Catalog></MetaDataObject>"
        )
    }

    grade = grade_workspace_semantics(
        "metadata-simple-attribute",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed
    assert "outside the single new Attribute" in " | ".join(grade.reasons)


def test_form_control_rejects_unrelated_form_restructure() -> None:
    metadata = b"<MetaDataObject><Catalog><ChildObjects/></Catalog></MetaDataObject>"
    baseline = {
        METADATA: metadata,
        FORM: (
            f'<Form><Commands><Command name="Keep"/></Commands><ChildItems>'
            f'<InputField name="Name"><DataPath>{OBJECT}.Description</DataPath></InputField>'
            "</ChildItems></Form>"
        ).encode(),
    }
    final = {
        METADATA: metadata,
        FORM: (
            f'<Form><Commands/><ChildItems><InputField name="Name"><DataPath>{OBJECT}.Description</DataPath>'
            f'</InputField><InputField name="GoldenCode"><DataPath>{OBJECT}.Code</DataPath></InputField>'
            "</ChildItems></Form>"
        ).encode(),
    }

    grade = grade_workspace_semantics(
        "form-simple-control",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed
    assert "outside the single new InputField" in " | ".join(grade.reasons)
