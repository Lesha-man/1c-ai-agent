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
_RESERVED_REFERENCE_PREFIXES = frozenset(
    {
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
    }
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
    if rest[:1] == ["Ext"] and len(rest) >= 2:
        child_name = rest[1].rsplit(".", 1)[0]
        child = (child_name,) if child_name else ()
    elif rest[:1] == ["Forms"] and len(rest) >= 2:
        form_name = rest[1].removesuffix(".xml")
        child = ("Form", form_name)
        if rest[-1].endswith("Module.bsl"):
            child += ("Module",)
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
    identifiers = {
        match.group(1)
        for match in _IDENTIFIER_CALL.finditer(content)
        if match.group(1) not in _RESERVED_REFERENCE_PREFIXES
    }
    return tuple(sorted(identifiers, key=lambda value: (value.casefold(), value)))


def match_sort_key(match: SearchMatch) -> tuple[str, int, str]:
    return match.path.value.casefold(), match.line or 0, match.excerpt
