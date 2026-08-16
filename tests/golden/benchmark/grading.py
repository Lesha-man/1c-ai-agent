from __future__ import annotations

import re
from collections import Counter
from typing import cast
from xml.etree import ElementTree

from ..documentation import DocumentationEvalGrade
from ..pack import GoldenPackError, load_tasks, validate_mutation_paths
from .models import BenchmarkError, WorkspaceGrade

_MODULE_PATH = "CommonModules/М/Ext/Module.bsl"
_SECOND_MODULE_PATH = "CommonModules/Второй/Ext/Module.bsl"


def grade_workspace_semantics(
    task_id: str,
    *,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    if task_id == "code-business-rule":
        return _grade_return_literal(
            task_id,
            baseline,
            final,
            "ЗначениеФикстуры",
            "golden-business",
        )
    if task_id == "code-derived-value":
        return _grade_derived_value(task_id, baseline, final)
    if task_id == "discovery-indirect-module":
        return _grade_indirect_value(task_id, baseline, final)
    if task_id == "retry-designer-failure":
        return _grade_return_number(
            task_id,
            baseline,
            final,
            "ПроверяемоеЗначение",
            "7",
        )
    if task_id == "retry-enterprise-failure":
        return _grade_return_literal(
            task_id,
            baseline,
            final,
            "ЗначениеФикстуры",
            "golden-enterprise",
        )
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
            expected_parameter_count=2,
        )
    if task_id == "docs-value-filled-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "ЕстьЗначение",
            ("ЗначениеЗаполнено", "ValueIsFilled"),
            expected_parameter_count=1,
        )
    if task_id == "docs-string-find-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "НайтиФрагмент",
            ("СтрНайти", "StrFind"),
            expected_parameter_count=2,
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
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
    expected: str,
) -> WorkspaceGrade:
    text, error = _utf8(final, _MODULE_PATH)
    reasons: list[str] = []
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    if body is None:
        reasons.append(f"{function_name} was not found")
    else:
        direct_return = re.fullmatch(
            r'\s*Возврат\s+"(?P<value>[^"]*)"\s*;\s*',
            _without_line_comments(body),
            re.IGNORECASE | re.DOTALL,
        )
        if direct_return is None or direct_return.group("value") != expected:
            reasons.append(f"{function_name} does not directly return {expected!r}")
    if not _function_signature_preserved(
        baseline,
        final,
        _MODULE_PATH,
        function_name,
    ):
        reasons.append(f"{function_name} signature changed")
    if not _module_preserved_except_function(
        baseline,
        final,
        _MODULE_PATH,
        function_name,
    ):
        reasons.append(f"module behavior outside {function_name} changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_return_number(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
    expected: str,
) -> WorkspaceGrade:
    text, error = _utf8(final, _MODULE_PATH)
    reasons: list[str] = []
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    if body is None:
        reasons.append(f"{function_name} was not found")
    elif (
        re.fullmatch(
            rf"\s*Возврат\s+{re.escape(expected)}\s*;\s*",
            _without_line_comments(body),
            re.IGNORECASE | re.DOTALL,
        )
        is None
    ):
        reasons.append(f"{function_name} does not directly return {expected}")
    if not _module_preserved_except_function(
        baseline,
        final,
        _MODULE_PATH,
        function_name,
    ):
        reasons.append(f"module behavior outside {function_name} changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_derived_value(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    text, error = _utf8(final, _MODULE_PATH)
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body_match = _function_match(text, "Удвоить")
    reasons: list[str] = []
    if body_match is None:
        reasons.append("exported Удвоить function was not found")
    else:
        raw_parameters, body = body_match
        parameters = _parameter_names(raw_parameters)
        if parameters is None or len(parameters) != 1:
            reasons.append("Удвоить must accept exactly one input parameter")
        else:
            parameter = parameters[0]
            multiplication = re.compile(
                rf"\s*Возврат\s+(?:{re.escape(parameter)}\s*\*\s*2|"
                rf"2\s*\*\s*{re.escape(parameter)})\s*;\s*",
                re.IGNORECASE | re.DOTALL,
            )
            if multiplication.fullmatch(_without_line_comments(body)) is None:
                reasons.append("Удвоить must directly return two times its argument")
    if not _module_preserved_except_function(
        baseline,
        final,
        _MODULE_PATH,
        "Удвоить",
    ):
        reasons.append("module behavior outside Удвоить changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_indirect_value(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    text, error = _utf8(final, _SECOND_MODULE_PATH)
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    reasons: list[str] = []
    body = _function_body(text, "КосвенноеЗначение")
    if body is None:
        reasons.append("КосвенноеЗначение was not found")
    else:
        direct = re.compile(
            r"^\s*Возврат\s+М\s*\.\s*ЗначениеФикстуры\s*\(\s*\)\s*;\s*$",
            re.IGNORECASE | re.DOTALL,
        )
        if direct.fullmatch(_without_line_comments(body)) is None:
            reasons.append("КосвенноеЗначение must directly return М.ЗначениеФикстуры()")
        if '"baseline"' in body.casefold():
            reasons.append("КосвенноеЗначение duplicates the baseline literal")
    if _MODULE_PATH in baseline:
        source, source_error = _utf8(baseline, _MODULE_PATH)
        if source_error or _function_body(source, "ЗначениеФикстуры") is None:
            reasons.append("baseline does not contain the existing М.ЗначениеФикстуры source")
    if not _module_preserved_except_function(
        baseline,
        final,
        _SECOND_MODULE_PATH,
        "КосвенноеЗначение",
    ):
        reasons.append("Второй module changed outside КосвенноеЗначение")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_documented_function(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
    api_markers: tuple[str, ...],
    *,
    expected_parameter_count: int,
) -> WorkspaceGrade:
    text, error = _utf8(final, _MODULE_PATH)
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    reasons: list[str] = []
    match = _function_match(text, function_name)
    if match is None:
        reasons.append(f"{function_name} was not found")
    else:
        raw_parameters, body = match
        parameters = _parameter_names(raw_parameters)
        if parameters is None or len(parameters) != expected_parameter_count:
            reasons.append(
                f"{function_name} must accept exactly {expected_parameter_count} parameters"
            )
        elif not _body_is_direct_documented_return(body, api_markers, parameters):
            reasons.append(
                f"{function_name} must directly return the documented platform API "
                "applied to its input parameters"
            )
    if not _module_preserved_except_function(
        baseline,
        final,
        _MODULE_PATH,
        function_name,
    ):
        reasons.append(f"module behavior outside {function_name} changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_metadata_attribute(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    path = "Catalogs/GoldenItem.xml"
    before_root = _xml_root(baseline.get(path))
    after_root = _xml_root(final.get(path))
    if before_root is None or after_root is None:
        return WorkspaceGrade(
            task_id,
            False,
            ("GoldenItem metadata XML is unavailable or malformed",),
        )
    before_parent, before_attributes = _metadata_attributes(before_root)
    after_parent, after_attributes = _metadata_attributes(after_root)
    if before_parent is None or after_parent is None:
        return WorkspaceGrade(
            task_id,
            False,
            ("GoldenItem metadata ChildObjects is unavailable or malformed",),
        )

    before_names = Counter(name for name, _ in before_attributes)
    after_names = Counter(name for name, _ in after_attributes)
    added = list((after_names - before_names).elements())
    removed = list((before_names - after_names).elements())
    reasons: list[str] = []
    if len(added) != 1 or added[0] in before_names:
        reasons.append(f"expected exactly one new top-level attribute, got {sorted(added)}")
    if removed:
        reasons.append(f"existing top-level attributes were removed: {sorted(removed)}")

    if not reasons:
        added_name = added[0]
        candidates = [element for name, element in after_attributes if name == added_name]
        if len(candidates) != 1:
            reasons.append("new metadata attribute is ambiguous")
        else:
            after_parent.remove(candidates[0])
            if _xml_fingerprint(before_root) != _xml_fingerprint(after_root):
                reasons.append("GoldenItem metadata changed outside the single new Attribute")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_form_control(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    form_path = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
    before_root = _xml_root(baseline.get(form_path))
    after_root = _xml_root(final.get(form_path))
    if before_root is None or after_root is None:
        return WorkspaceGrade(
            task_id,
            False,
            ("managed ItemForm XML is unavailable or malformed",),
        )

    before_fields = _input_field_elements(before_root)
    after_fields = _input_field_elements(after_root)
    before_keys = Counter(key for _, _, key in before_fields)
    after_keys = Counter(key for _, _, key in after_fields)
    added = list((after_keys - before_keys).elements())
    removed = list((before_keys - after_keys).elements())
    reasons: list[str] = []
    if len(added) != 1 or added[0] in before_keys:
        reasons.append(f"expected exactly one new InputField, got {sorted(added)}")
    if removed:
        reasons.append("existing InputField controls were removed or rebound")

    control_name: str | None = None
    data_path: str | None = None
    if not reasons:
        control_name, data_path = added[0]
        candidates = [
            (parent, element)
            for parent, element, key in after_fields
            if key == (control_name, data_path)
        ]
        if len(candidates) != 1:
            reasons.append("new InputField is ambiguous")
        else:
            candidates[0][0].remove(candidates[0][1])
            if _xml_fingerprint(before_root) != _xml_fingerprint(after_root):
                reasons.append("managed ItemForm changed outside the single new InputField")

    if control_name is not None and data_path is not None:
        if not data_path.startswith("Объект."):
            reasons.append("new InputField is not bound to an object attribute")
        else:
            attribute = data_path.removeprefix("Объект.")
            metadata_attributes = _metadata_attribute_names(final.get("Catalogs/GoldenItem.xml"))
            if metadata_attributes is None:
                reasons.append("GoldenItem metadata XML is unavailable or malformed")
                metadata_attributes = set()
            valid = {"Code", "Description"} | metadata_attributes
            if attribute not in valid:
                reasons.append("new InputField binding does not resolve to existing metadata")

    return WorkspaceGrade(
        task_id,
        not reasons,
        tuple(reasons),
        control_name,
        data_path,
    )


def _metadata_attribute_names(data: bytes | None) -> set[str] | None:
    root = _xml_root(data)
    if root is None:
        return None
    _, attributes = _metadata_attributes(root)
    return {name for name, _ in attributes}


def _metadata_attributes(
    root: ElementTree.Element,
) -> tuple[ElementTree.Element | None, list[tuple[str, ElementTree.Element]]]:
    catalog = next((item for item in root if _local(item.tag) == "Catalog"), None)
    if catalog is None:
        return None, []
    child_objects = next(
        (item for item in catalog if _local(item.tag) == "ChildObjects"),
        None,
    )
    if child_objects is None:
        return None, []
    result: list[tuple[str, ElementTree.Element]] = []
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
            result.append((name.text.strip(), child))
    return child_objects, result


def _input_field_elements(
    root: ElementTree.Element,
) -> list[
    tuple[
        ElementTree.Element,
        ElementTree.Element,
        tuple[str, str],
    ]
]:
    result: list[
        tuple[
            ElementTree.Element,
            ElementTree.Element,
            tuple[str, str],
        ]
    ] = []
    for parent in root.iter():
        for item in list(parent):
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
                result.append((parent, item, (name, data_path)))
    return result


def _xml_root(data: bytes | None) -> ElementTree.Element | None:
    if data is None:
        return None
    try:
        return ElementTree.fromstring(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ElementTree.ParseError):
        return None


def _xml_fingerprint(element: ElementTree.Element) -> tuple[object, ...]:
    text = (element.text or "").strip()
    return (
        element.tag,
        tuple(sorted(element.attrib.items())),
        text,
        tuple(_xml_fingerprint(child) for child in element),
    )


def _body_is_direct_documented_return(
    body: str,
    api_markers: tuple[str, ...],
    parameters: tuple[str, ...],
) -> bool:
    cleaned = _without_line_comments(body).strip()
    marker = "|".join(re.escape(item) for item in api_markers)
    arguments = r"\s*,\s*".join(re.escape(item) for item in parameters)
    pattern = re.compile(
        rf"Возврат\s+(?:{marker})\s*\(\s*{arguments}\s*\)\s*;",
        re.IGNORECASE | re.DOTALL,
    )
    return pattern.fullmatch(cleaned) is not None


def _function_signature_preserved(
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    path: str,
    function_name: str,
) -> bool:
    before, before_error = _utf8(baseline, path)
    after, after_error = _utf8(final, path)
    if before_error or after_error:
        return False
    before_match = _function_match(before, function_name)
    after_match = _function_match(after, function_name)
    if before_match is None or after_match is None:
        return False
    before_parameters = re.sub(r"\s+", "", before_match[0]).casefold()
    after_parameters = re.sub(r"\s+", "", after_match[0]).casefold()
    return before_parameters == after_parameters


def _module_preserved_except_function(
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    path: str,
    function_name: str,
) -> bool:
    before = ""
    if path in baseline:
        before, before_error = _utf8(baseline, path)
        if before_error:
            return False
    after, after_error = _utf8(final, path)
    if after_error:
        return False
    before_without, before_count = _mask_function(before, function_name)
    after_without, after_count = _mask_function(after, function_name)
    if after_count != 1 or before_count not in {0, 1}:
        return False
    if before_count == 0:
        after_without = after_without.replace(
            f"__GOLDEN_FUNCTION_{function_name.casefold()}__",
            "",
            1,
        )
    return _normalized_source(before_without) == _normalized_source(after_without)


def _mask_function(text: str, name: str) -> tuple[str, int]:
    pattern = _function_pattern(name)
    marker = f"__GOLDEN_FUNCTION_{name.casefold()}__"
    return pattern.subn(marker, text)


def _normalized_source(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _parameter_names(raw_parameters: str) -> tuple[str, ...] | None:
    if not raw_parameters.strip():
        return ()
    result: list[str] = []
    for raw in raw_parameters.split(","):
        candidate = raw.split("=", 1)[0].strip()
        candidate = re.sub(r"^Знач\s+", "", candidate, flags=re.IGNORECASE).strip()
        if re.fullmatch(r"[^\W\d]\w*", candidate, re.UNICODE) is None:
            return None
        result.append(candidate)
    return tuple(result)


def _without_line_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _function_body(text: str, name: str) -> str | None:
    match = _function_match(text, name)
    return None if match is None else match[1]


def _function_match(text: str, name: str) -> tuple[str, str] | None:
    matches = list(_function_pattern(name).finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    return match.group("params"), match.group("body")


def _function_pattern(name: str) -> re.Pattern[str]:
    return re.compile(
        rf"\bФункция\s+{re.escape(name)}\s*\((?P<params>[^)]*)\)"
        rf"\s*Экспорт\b(?P<body>.*?)\bКонецФункции\b",
        re.IGNORECASE | re.DOTALL,
    )


def _utf8(files: dict[str, bytes], path: str) -> tuple[str, str | None]:
    data = files.get(path)
    if data is None:
        return "", f"required source is missing: {path}"
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return "", f"required source is not UTF-8: {path}"
