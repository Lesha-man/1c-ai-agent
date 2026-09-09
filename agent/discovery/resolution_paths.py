from __future__ import annotations

from tools.onec import ConfigurationTarget, SearchMatch, SourcePath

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


def canonical_metadata_root_paths(name: str) -> tuple[SourcePath, ...]:
    """Return canonical top-level exported-source paths for one metadata object name."""

    result: list[SourcePath] = []
    for directory in sorted(_OBJECT_DIRS, key=str.casefold):
        try:
            result.append(SourcePath(f"{directory}/{name}.xml"))
        except ValueError:
            return ()
    return tuple(result)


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


def match_sort_key(match: SearchMatch) -> tuple[str, int, str]:
    return match.path.value.casefold(), match.line or 0, match.excerpt
