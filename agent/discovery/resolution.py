from __future__ import annotations

import re
from dataclasses import dataclass

from tools.onec import ConfigurationTarget, SearchMatch, SourcePath

_MEMBER_CALL = re.compile(
    r"(?<!\w)([^\W\d]\w*)\s*\.\s*([^\W\d]\w*)\s*\(",
    re.UNICODE,
)
_DEFINITION = re.compile(
    r"^\s*(?:Процедура|Функция|Procedure|Function)\s+([^\W\d]\w*)\b",
    re.IGNORECASE | re.UNICODE,
)
_OBJECT_DIRS = {
    "AccountingRegisters": "AccountingRegister",
    "AccumulationRegisters": "AccumulationRegister",
    "BusinessProcesses": "BusinessProcess",
    "CalculationRegisters": "CalculationRegister",
    "Catalogs": "Catalog",
    "ChartsOfAccounts": "ChartOfAccounts",
    "ChartsOfCalculationTypes": "ChartOfCalculationTypes",
    "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
    "CommonCommands": "CommonCommand",
    "CommonForms": "CommonForm",
    "CommonModules": "CommonModule",
    "CommonPictures": "CommonPicture",
    "CommonTemplates": "CommonTemplate",
    "Constants": "Constant",
    "DataProcessors": "DataProcessor",
    "DefinedTypes": "DefinedType",
    "Documents": "Document",
    "Enums": "Enum",
    "ExchangePlans": "ExchangePlan",
    "FilterCriteria": "FilterCriterion",
    "FunctionalOptions": "FunctionalOption",
    "HTTPServices": "HTTPService",
    "InformationRegisters": "InformationRegister",
    "Reports": "Report",
    "Roles": "Role",
    "SessionParameters": "SessionParameter",
    "Subsystems": "Subsystem",
    "Tasks": "Task",
    "WebServices": "WebService",
    "WSReferences": "WSReference",
    "XDTOPackages": "XDTOPackage",
}
_CHILD_DIRS = {
    "Forms": "Form",
    "Commands": "Command",
    "Templates": "Template",
}
_RESERVED_REFERENCE_PREFIXES = frozenset(
    value.casefold()
    for value in (
        "ЭтотОбъект",
        "Объект",
        "Элементы",
        "Параметры",
        "Форма",
        "ThisObject",
        "Object",
        "Items",
        "Parameters",
        "Form",
    )
)


@dataclass(frozen=True, slots=True)
class DependencyReference:
    receiver: str
    member: str


def resolve_source_resource(path: SourcePath) -> tuple[str, ConfigurationTarget | None]:
    parts = path.value.split("/")
    layer = "main"
    offset = 0
    if len(parts) >= 3 and parts[0] == "Extensions":
        layer = f"extension:{parts[1]}"
        offset = 2
    logical = parts[offset:]
    if len(logical) < 2:
        return layer, None
    object_type = _OBJECT_DIRS.get(logical[0])
    if object_type is None:
        return layer, None
    name = logical[1].removesuffix(".xml")
    if not name:
        return layer, None

    rest = logical[2:]
    child: tuple[str, ...] = ()
    if rest and rest[0] in _CHILD_DIRS and len(rest) >= 2:
        child_name = rest[1].removesuffix(".xml")
        if child_name:
            child = (_CHILD_DIRS[rest[0]], child_name)
    try:
        return layer, ConfigurationTarget(object_type, name, child)
    except ValueError:
        return layer, None


def canonical_common_module_path(layer: str, name: str) -> SourcePath:
    prefix = ""
    if layer.startswith("extension:"):
        prefix = f"Extensions/{layer.split(':', 1)[1]}/"
    return SourcePath(f"{prefix}CommonModules/{name}/Ext/Module.bsl")


def matching_common_modules(
    matches: tuple[SearchMatch, ...],
    identifier: str,
) -> tuple[tuple[str, ConfigurationTarget], ...]:
    resolved: dict[tuple[str, str], ConfigurationTarget] = {}
    for match in sorted(matches, key=match_sort_key):
        layer, target = resolve_source_resource(match.path)
        if (
            target is not None
            and target.object_type == "CommonModule"
            and target.name.casefold() == identifier.casefold()
        ):
            base = ConfigurationTarget("CommonModule", target.name)
            resolved[(layer, base.reference)] = base
    return tuple(
        (layer, target)
        for (layer, _), target in sorted(resolved.items())
    )


def dependency_references(content: str) -> tuple[DependencyReference, ...]:
    code = _strip_bsl_non_code(content)
    found: dict[tuple[str, str], DependencyReference] = {}
    for match in _MEMBER_CALL.finditer(code):
        receiver = match.group(1)
        member = match.group(2)
        if receiver.casefold() in _RESERVED_REFERENCE_PREFIXES:
            continue
        key = (receiver.casefold(), member.casefold())
        found.setdefault(key, DependencyReference(receiver, member))
    return tuple(found[key] for key in sorted(found))


def dependency_identifiers(content: str) -> tuple[str, ...]:
    values: dict[str, str] = {}
    for reference in dependency_references(content):
        values.setdefault(reference.receiver.casefold(), reference.receiver)
    return tuple(values[key] for key in sorted(values))


def member_definition_lines(content: str, members: set[str]) -> set[int]:
    requested = {member.casefold() for member in members}
    if not requested:
        return set()
    code = _strip_bsl_non_code(content)
    lines: set[int] = set()
    for line_number, line in enumerate(code.splitlines(), 1):
        match = _DEFINITION.match(line)
        if match is not None and match.group(1).casefold() in requested:
            lines.add(line_number)
    return lines


def match_sort_key(match: SearchMatch) -> tuple[str, int, str]:
    return match.path.value.casefold(), match.line or 0, match.excerpt


def _strip_bsl_non_code(content: str) -> str:
    output: list[str] = []
    index = 0
    in_string = False
    while index < len(content):
        char = content[index]
        if in_string:
            if char == '"':
                if index + 1 < len(content) and content[index + 1] == '"':
                    output.extend((" ", " "))
                    index += 2
                    continue
                in_string = False
                output.append(" ")
            else:
                output.append("\n" if char == "\n" else " ")
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(" ")
            index += 1
            continue
        if char == "/" and index + 1 < len(content) and content[index + 1] == "/":
            output.extend((" ", " "))
            index += 2
            while index < len(content) and content[index] != "\n":
                output.append(" ")
                index += 1
            continue
        output.append(char)
        index += 1
    return "".join(output)
