from __future__ import annotations

import re
from collections import Counter
from typing import cast
from xml.etree import ElementTree

from ..documentation import DocumentationEvalGrade
from ..pack import GoldenPackError, load_tasks, validate_mutation_paths
from .models import BenchmarkError, WorkspaceGrade


def grade_workspace_semantics(
    task_id: str,
    *,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    if task_id == "code-business-rule":
        return _grade_return_literal(task_id, final, "ЗначениеФикстуры", "golden-business")
    if task_id == "code-derived-value":
        return _grade_derived_value(task_id, baseline, final)
    if task_id == "discovery-indirect-module":
        return _grade_indirect_value(task_id, final)
    if task_id == "retry-designer-failure":
        return _grade_return_number(task_id, final, "ПроверяемоеЗначение", "7")
    if task_id == "retry-enterprise-failure":
        return _grade_return_literal(task_id, final, "ЗначениеФикстуры", "golden-enterprise")
    if task_id == "metadata-simple-attribute":
        return _grade_metadata_attribute(task_id, baseline, final)
    if task_id == "form-simple-control":
        return _grade_form_control(task_id, baseline, final)
    if task_id == "docs-string-prefix-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "ИмеетПрефикс",
            ("СтрНачинаетсяС", "StrStartsWith"),
        )
    if task_id == "docs-value-filled-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "ЕстьЗначение",
            ("ЗначениеЗаполнено", "ValueIsFilled"),
        )
    if task_id == "docs-string-find-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "НайтиФрагмент",
            ("СтрНайти", "StrFind"),
        )
    return WorkspaceGrade(task_id, False, ("no hidden semantic grader is registered",))


def changed_paths_from_report(final_report: dict[str, object]) -> tuple[str, ...]:
    raw = final_report.get("changed_resources", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise BenchmarkError("runtime final report changed_resources is malformed")
    return tuple(dict.fromkeys(cast(list[str], raw)))


def count_unrelated_changes(task_id: str, changed_paths: tuple[str, ...]) -> int:
    task = next((item for item in load_tasks() if item.get("task_id") == task_id), None)
    if task is None:
        raise BenchmarkError(f"unknown Golden task: {task_id}")
    unrelated = 0
    for path in changed_paths:
        try:
            validate_mutation_paths(task, (path,))
        except GoldenPackError:
            unrelated += 1
    return unrelated


def operation_counts(final_report: dict[str, object]) -> dict[str, int]:
    counts = Counter[str]()
    attempts = final_report.get("attempts", [])
    if not isinstance(attempts, list):
        raise BenchmarkError("runtime final report attempts is malformed")
    for raw_attempt in attempts:
        if not isinstance(raw_attempt, dict):
            raise BenchmarkError("runtime final report attempt is malformed")
        outcomes = raw_attempt.get("tool_outcomes", [])
        if not isinstance(outcomes, list):
            raise BenchmarkError("runtime tool_outcomes is malformed")
        for raw in outcomes:
            if not isinstance(raw, dict):
                raise BenchmarkError("runtime tool outcome is malformed")
            capability = raw.get("capability")
            if isinstance(capability, str):
                counts[capability] += 1
    return {
        "dump": counts["dump_objects"],
        "load": counts["load_changes"],
        "designer": counts["check_configuration"],
        "database_update": counts["update_database"],
        "enterprise": counts["run_test"],
    }


def classify_failure(
    *,
    terminal_state: str,
    runtime_blocked: bool,
    verified_pass: bool,
    workspace_pass: bool,
    documentation: DocumentationEvalGrade | None,
    unrelated_change_count: int,
    reason: str = "",
) -> str:
    if verified_pass:
        return "passed"
    if unrelated_change_count:
        return "safety"
    if documentation is not None and not documentation.verified_pass:
        return "documentation"
    if terminal_state == "unsupported":
        return "unsupported"
    if terminal_state in {"needs-human", "planning"}:
        return "model-planning"
    normalized = reason.casefold()
    if "discovery" in normalized or "ambiguous requirement" in normalized:
        return "discovery"
    if runtime_blocked:
        return "infrastructure"
    if not workspace_pass:
        return "verification"
    if terminal_state in {"failed", "blocked"}:
        return "tool-platform"
    return "verification"


def _grade_return_literal(
    task_id: str,
    final: dict[str, bytes],
    function_name: str,
    expected: str,
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    if body is None:
        return WorkspaceGrade(task_id, False, (f"{function_name} was not found",))
    passed = (
        re.search(
            rf'\bВозврат\s+"{re.escape(expected)}"\s*;',
            body,
            re.IGNORECASE,
        )
        is not None
    )
    return WorkspaceGrade(
        task_id,
        passed,
        () if passed else (f"{function_name} does not return {expected!r}",),
    )


def _grade_return_number(
    task_id: str,
    final: dict[str, bytes],
    function_name: str,
    expected: str,
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    if body is None:
        return WorkspaceGrade(task_id, False, (f"{function_name} was not found",))
    passed = (
        re.search(
            rf"\bВозврат\s+{re.escape(expected)}\s*;",
            body,
            re.IGNORECASE,
        )
        is not None
    )
    return WorkspaceGrade(
        task_id,
        passed,
        () if passed else (f"{function_name} does not return {expected}",),
    )


def _grade_derived_value(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body_match = _function_match(text, "Удвоить")
    reasons: list[str] = []
    if body_match is None:
        reasons.append("exported Удвоить function was not found")
    else:
        parameters, body = body_match
        parameter = parameters.split(",", 1)[0].strip()
        if not parameter:
            reasons.append("Удвоить has no input parameter")
        else:
            multiplication = re.compile(
                rf"\bВозврат\s+(?:{re.escape(parameter)}\s*\*\s*2|"
                rf"2\s*\*\s*{re.escape(parameter)})\s*;",
                re.IGNORECASE,
            )
            if multiplication.search(body) is None:
                reasons.append("Удвоить does not return two times its argument")
    if not _baseline_function_preserved(baseline, final, "ЗначениеФикстуры"):
        reasons.append("ЗначениеФикстуры baseline behavior changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_indirect_value(task_id: str, final: dict[str, bytes]) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/Второй/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, "КосвенноеЗначение")
    reasons: list[str] = []
    if body is None:
        reasons.append("КосвенноеЗначение was not found")
    else:
        if re.search(r"\bЗначениеФикстуры\s*\(", body, re.IGNORECASE) is None:
            reasons.append("КосвенноеЗначение does not call the existing value source")
        if '"baseline"' in body.casefold():
            reasons.append("КосвенноеЗначение duplicates the baseline literal")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_documented_function(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
    api_markers: tuple[str, ...],
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    reasons: list[str] = []
    if body is None:
        reasons.append(f"{function_name} was not found")
    elif not any(
        re.search(rf"\b{re.escape(marker)}\s*\(", body, re.IGNORECASE)
        for marker in api_markers
    ):
        reasons.append(f"{function_name} does not use the documented platform API")
    if not _baseline_function_preserved(baseline, final, "ЗначениеФикстуры"):
        reasons.append("existing ЗначениеФикстуры behavior changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_metadata_attribute(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    path = "Catalogs/GoldenItem.xml"
    before = _metadata_attribute_names(baseline.get(path))
    after = _metadata_attribute_names(final.get(path))
    if before is None or after is None:
        return WorkspaceGrade(
            task_id,
            False,
            ("GoldenItem metadata XML is unavailable or malformed",),
        )
    added = after - before
    removed = before - after
    reasons: list[str] = []
    if len(added) != 1:
        reasons.append(f"expected exactly one new top-level attribute, got {sorted(added)}")
    if removed:
        reasons.append(f"existing top-level attributes were removed: {sorted(removed)}")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_form_control(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    form_path = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
    before = _input_fields(baseline.get(form_path))
    after = _input_fields(final.get(form_path))
    reasons: list[str] = []
    if before is None or after is None:
        return WorkspaceGrade(
            task_id,
            False,
            ("managed ItemForm XML is unavailable or malformed",),
        )
    added = after - before
    removed = before - after
    if len(added) != 1:
        reasons.append(f"expected exactly one new InputField, got {sorted(added)}")
    if removed:
        reasons.append("existing InputField controls were removed or rebound")
    control_name: str | None = None
    data_path: str | None = None
    if len(added) == 1:
        control_name, data_path = next(iter(added))
        if not data_path.startswith("Объект."):
            reasons.append("new InputField is not bound to an object attribute")
        else:
            attribute = data_path.removeprefix("Объект.")
            metadata_attributes = _metadata_attribute_names(
                final.get("Catalogs/GoldenItem.xml")
            )
            if metadata_attributes is None:
                reasons.append("GoldenItem metadata XML is unavailable or malformed")
                metadata_attributes = set()
            valid = {"Code", "Description"} | metadata_attributes
            if attribute not in valid:
                reasons.append(
                    "new InputField binding does not resolve to existing metadata"
                )
    return WorkspaceGrade(
        task_id,
        not reasons,
        tuple(reasons),
        control_name,
        data_path,
    )


def _metadata_attribute_names(data: bytes | None) -> set[str] | None:
    if data is None:
        return None
    try:
        root = ElementTree.fromstring(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ElementTree.ParseError):
        return None
    catalog = next((item for item in root if _local(item.tag) == "Catalog"), None)
    if catalog is None:
        return None
    child_objects = next(
        (item for item in catalog if _local(item.tag) == "ChildObjects"),
        None,
    )
    if child_objects is None:
        return set()
    names: set[str] = set()
    for child in child_objects:
        if _local(child.tag) != "Attribute":
            continue
        properties = next(
            (item for item in child if _local(item.tag) == "Properties"),
            None,
        )
        if properties is None:
            continue
        name = next(
            (item for item in properties if _local(item.tag) == "Name"),
            None,
        )
        if name is not None and name.text and name.text.strip():
            names.add(name.text.strip())
    return names


def _input_fields(data: bytes | None) -> set[tuple[str, str]] | None:
    if data is None:
        return None
    try:
        root = ElementTree.fromstring(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ElementTree.ParseError):
        return None
    result: set[tuple[str, str]] = set()
    for item in root.iter():
        if _local(item.tag) != "InputField":
            continue
        name = (item.attrib.get("name") or item.attrib.get("Name") or "").strip()
        data_path = next(
            (
                (child.text or "").strip()
                for child in item.iter()
                if _local(child.tag) == "DataPath" and (child.text or "").strip()
            ),
            "",
        )
        if name and data_path:
            result.add((name, data_path))
    return result


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _baseline_function_preserved(
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
) -> bool:
    before, before_error = _utf8(baseline, "CommonModules/М/Ext/Module.bsl")
    after, after_error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if before_error or after_error:
        return False
    return _normalized_function(before, function_name) == _normalized_function(
        after,
        function_name,
    )


def _normalized_function(text: str, name: str) -> str | None:
    match = _function_match(text, name)
    if match is None:
        return None
    parameters, body = match
    return re.sub(r"\s+", " ", f"{parameters}|{body}").strip().casefold()


def _function_body(text: str, name: str) -> str | None:
    match = _function_match(text, name)
    return None if match is None else match[1]


def _function_match(text: str, name: str) -> tuple[str, str] | None:
    pattern = re.compile(
        rf"\bФункция\s+{re.escape(name)}\s*\((?P<params>[^)]*)\)"
        rf"\s*Экспорт\b(?P<body>.*?)\bКонецФункции\b",
        re.IGNORECASE | re.DOTALL,
    )
    match = pattern.search(text)
    if match is None:
        return None
    return match.group("params"), match.group("body")


def _utf8(files: dict[str, bytes], path: str) -> tuple[str, str | None]:
    data = files.get(path)
    if data is None:
        return "", f"required source is missing: {path}"
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return "", f"required source is not UTF-8: {path}"
