from __future__ import annotations

import re

from tools.onec import ConfigurationTarget, SearchMatch, SourcePath

_IDENTIFIER_CALL = re.compile(r"(?<!\w)([^\W\d]\w*)\s*\.", re.UNICODE)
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
    return tuple((layer, target) for (layer, _), target in sorted(resolved.items()))


def dependency_identifiers(content: str) -> tuple[str, ...]:
    code = _strip_bsl_non_code(content)
    identifiers = {
        match.group(1)
        for match in _IDENTIFIER_CALL.finditer(code)
        if match.group(1).casefold() not in _RESERVED_REFERENCE_PREFIXES
    }
    return tuple(sorted(identifiers, key=lambda value: (value.casefold(), value)))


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
