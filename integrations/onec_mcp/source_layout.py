from __future__ import annotations

from tools.onec import ConfigurationTarget, SourcePath

_TYPE_TO_FOLDER = {
    "Document": "Documents",
    "Catalog": "Catalogs",
    "CommonModule": "CommonModules",
    "InformationRegister": "InformationRegisters",
    "AccumulationRegister": "AccumulationRegisters",
    "DataProcessor": "DataProcessors",
    "Report": "Reports",
    "Enum": "Enums",
    "ChartOfCharacteristicTypes": "ChartsOfCharacteristicTypes",
    "BusinessProcess": "BusinessProcesses",
    "Task": "Tasks",
    "Constant": "Constants",
    "Role": "Roles",
    "Subsystem": "Subsystems",
    "AccountingRegister": "AccountingRegisters",
    "CalculationRegister": "CalculationRegisters",
    "ChartOfAccounts": "ChartsOfAccounts",
    "ExchangePlan": "ExchangePlans",
    "ChartOfCalculationTypes": "ChartsOfCalculationTypes",
    "CommonForm": "CommonForms",
    "CommonCommand": "CommonCommands",
    "CommonTemplate": "CommonTemplates",
    "CommonPicture": "CommonPictures",
    "DefinedType": "DefinedTypes",
    "FunctionalOption": "FunctionalOptions",
    "SessionParameter": "SessionParameters",
    "FilterCriterion": "FilterCriteria",
    "HTTPService": "HTTPServices",
    "WebService": "WebServices",
    "WSReference": "WSReferences",
    "XDTOPackage": "XDTOPackages",
}


def metadata_object_folder(object_type: str) -> str | None:
    return _TYPE_TO_FOLDER.get(object_type)


def metadata_root_source_path(target: ConfigurationTarget) -> SourcePath:
    if target.child_path:
        raise ValueError("MCP metadata root source path requires a top-level target")
    folder = metadata_object_folder(target.object_type)
    if folder is None:
        raise ValueError(f"unsupported MCP metadata object type: {target.object_type}")
    return SourcePath(f"{folder}/{target.name}.xml")


__all__ = ["metadata_object_folder", "metadata_root_source_path"]
