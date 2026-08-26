from __future__ import annotations

from pathlib import Path

import pytest

from integrations.effective_configuration import ExistingExtensionInput
from integrations.extension_module_policy import (
    ExtensionModuleBinding,
    ExtensionModuleClass,
    assess_extension_module,
)
from tools.onec import SourcePath

ROOT = Path(__file__).resolve().parents[1]
_BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
_EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
_COMMON = SourcePath("CommonModules/ClientPatch/Ext/Module.bsl")
_CATALOG = SourcePath("Catalogs/GoldenItem/Ext/ObjectModule.bsl")
_MANAGER = SourcePath("Catalogs/GoldenItem/Ext/ManagerModule.bsl")
_BASE_COMMON_UUID = "11111111-1111-4111-8111-111111111111"
_EXTENSION_COMMON_UUID = "22222222-2222-4222-8222-222222222222"
_BASE_CATALOG_UUID = "33333333-3333-4333-8333-333333333333"
_EXTENSION_CATALOG_UUID = "44444444-4444-4444-8444-444444444444"
_REPOSITORY_BASE_CATALOG_UUID = "e0a8301f-9eb6-4f2c-83a4-2661aac85e69"
_REPOSITORY_EXTENSION_CATALOG_UUID = "f3d86d30-f077-4d8c-9dcb-6e431a25bfe1"


def _metadata_xml(
    kind: str,
    name: str,
    uuid: str,
    *,
    adopted_from: str | None = None,
    client_managed_application: bool | None = None,
) -> str:
    properties = []
    if adopted_from is not None:
        properties.append("<ObjectBelonging>Adopted</ObjectBelonging>")
    properties.append(f"<Name>{name}</Name>")
    properties.append("<Comment/>")
    if adopted_from is not None:
        properties.append(
            f"<ExtendedConfigurationObject>{adopted_from}</ExtendedConfigurationObject>"
        )
    if client_managed_application is not None:
        properties.extend(
            (
                "<Global>false</Global>",
                "<ClientManagedApplication>"
                + str(client_managed_application).lower()
                + "</ClientManagedApplication>",
                "<Server>false</Server>",
                "<ExternalConnection>false</ExternalConnection>",
                "<ClientOrdinaryApplication>false</ClientOrdinaryApplication>",
                "<ServerCall>false</ServerCall>",
                "<Privileged>false</Privileged>",
                "<ReturnValuesReuse>DontUse</ReturnValuesReuse>",
            )
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" version="2.17">\n'
        f'  <{kind} uuid="{uuid}">\n'
        "    <InternalInfo/>\n"
        "    <Properties>" + "".join(properties) + "</Properties>\n"
        "    <ChildObjects/>\n"
        f"  </{kind}>\n"
        "</MetaDataObject>\n"
    )


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _common_sources(
    tmp_path: Path,
    *,
    extension_client: bool | None = True,
) -> tuple[Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir(parents=True)
    extension.mkdir(parents=True)
    _write(
        base,
        "CommonModules/ClientPatch.xml",
        _metadata_xml(
            "CommonModule",
            "ClientPatch",
            _BASE_COMMON_UUID,
            client_managed_application=True,
        ),
    )
    _write(
        extension,
        "CommonModules/ClientPatch.xml",
        _metadata_xml(
            "CommonModule",
            "ClientPatch",
            _EXTENSION_COMMON_UUID,
            adopted_from=_BASE_COMMON_UUID,
            client_managed_application=extension_client,
        ),
    )
    _write(base, _COMMON.value, "Функция Значение() Экспорт\nВозврат 1;\nКонецФункции\n")
    _write(
        extension,
        _COMMON.value,
        '&Вместо("Значение")\nФункция ПатчЗначение()\nВозврат 2;\nКонецФункции\n',
    )
    return base, extension


def _catalog_sources(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir(parents=True)
    extension.mkdir(parents=True)
    _write(
        base,
        "Catalogs/GoldenItem.xml",
        _metadata_xml("Catalog", "GoldenItem", _BASE_CATALOG_UUID),
    )
    _write(
        extension,
        "Catalogs/GoldenItem.xml",
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _EXTENSION_CATALOG_UUID,
            adopted_from=_BASE_CATALOG_UUID,
        ),
    )
    _write(base, _CATALOG.value, "Процедура ПередЗаписью(Отказ)\nКонецПроцедуры\n")
    _write(
        extension,
        _CATALOG.value,
        '&После("ПередЗаписью")\nПроцедура ПатчПередЗаписью(Отказ)\nКонецПроцедуры\n',
    )
    return base, extension


def test_repository_catalog_fixture_has_typed_adopted_binding() -> None:
    assessment = assess_extension_module(_BASE_FIXTURE, _EXTENSION_FIXTURE, _CATALOG)

    assert assessment.supported
    assert assessment.binding is not None
    assert assessment.binding.module_class is ExtensionModuleClass.CATALOG_OBJECT
    assert assessment.binding.base_object_uuid == _REPOSITORY_BASE_CATALOG_UUID
    assert assessment.binding.extension_object_uuid == _REPOSITORY_EXTENSION_CATALOG_UUID
    assert assessment.binding.logical_source == _CATALOG
    assert assessment.binding.physical_source == _CATALOG


def test_binding_rejects_unsupported_or_mismatched_source_shape() -> None:
    with pytest.raises(ValueError, match="repository-certified source shape"):
        ExtensionModuleBinding(
            SourcePath("Catalogs/GoldenItem/Ext/ManagerModule.bsl"),
            SourcePath("Catalogs/GoldenItem/Ext/ManagerModule.bsl"),
            ExtensionModuleClass.CATALOG_MANAGER,
            "a" * 64,
            "b" * 64,
        )
    with pytest.raises(ValueError, match="repository-certified source shape"):
        ExtensionModuleBinding(
            SourcePath("Catalogs/GoldenItem/Ext/ObjectModule.bsl"),
            SourcePath("Catalogs/GoldenItem/Ext/ObjectModule.bsl"),
            ExtensionModuleClass.COMMON_MODULE,
            "a" * 64,
            "b" * 64,
            "c" * 64,
            "d" * 64,
            _BASE_CATALOG_UUID,
            _EXTENSION_CATALOG_UUID,
        )


def test_common_module_binding_uses_adopted_identity_and_managed_client_evidence(
    tmp_path: Path,
) -> None:
    base, extension = _common_sources(tmp_path)

    assessment = assess_extension_module(base, extension, _COMMON)

    assert assessment.supported
    binding = assessment.binding
    assert binding is not None
    assert binding.module_class is ExtensionModuleClass.COMMON_MODULE
    assert binding.logical_source == _COMMON
    assert binding.physical_source == _COMMON
    assert binding.base_object_uuid == _BASE_COMMON_UUID
    assert binding.extension_object_uuid == _EXTENSION_COMMON_UUID
    assert binding.base_module_sha256 != binding.extension_module_sha256
    assert binding.identity_sha256 == binding.to_dict()["identity_sha256"]


def test_catalog_object_module_binding_is_not_a_path_only_allowlist(tmp_path: Path) -> None:
    base, extension = _catalog_sources(tmp_path)

    assessment = assess_extension_module(base, extension, _CATALOG)

    assert assessment.supported
    assert assessment.binding is not None
    assert assessment.binding.module_class is ExtensionModuleClass.CATALOG_OBJECT
    assert assessment.binding.base_object_uuid == _BASE_CATALOG_UUID
    assert assessment.binding.extension_object_uuid == _EXTENSION_CATALOG_UUID


def test_adopted_uuid_mismatch_blocks_catalog_module(tmp_path: Path) -> None:
    base, extension = _catalog_sources(tmp_path)
    _write(
        extension,
        "Catalogs/GoldenItem.xml",
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _EXTENSION_CATALOG_UUID,
            adopted_from=_BASE_COMMON_UUID,
        ),
    )

    assessment = assess_extension_module(base, extension, _CATALOG)

    assert not assessment.supported
    assert assessment.binding is None
    assert "ExtendedConfigurationObject" in assessment.reason


def test_noncanonical_metadata_uuid_fails_closed(tmp_path: Path) -> None:
    base, extension = _catalog_sources(tmp_path)
    _write(
        extension,
        "Catalogs/GoldenItem.xml",
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            "not-a-uuid",
            adopted_from=_BASE_CATALOG_UUID,
        ),
    )

    assessment = assess_extension_module(base, extension, _CATALOG)

    assert not assessment.supported
    assert assessment.binding is None
    assert "UUID" in assessment.reason
    assert not assessment.direct_fallback_safe


def test_server_only_common_module_remains_fail_closed(tmp_path: Path) -> None:
    base, extension = _common_sources(tmp_path)
    _write(
        base,
        "CommonModules/ClientPatch.xml",
        _metadata_xml(
            "CommonModule",
            "ClientPatch",
            _BASE_COMMON_UUID,
            client_managed_application=False,
        ),
    )

    assessment = assess_extension_module(base, extension, _COMMON)

    assert not assessment.supported
    assert assessment.binding is None
    assert "server-only" in assessment.reason


def test_extension_explicitly_disabling_client_execution_blocks_common_module(
    tmp_path: Path,
) -> None:
    base, extension = _common_sources(tmp_path, extension_client=False)

    assessment = assess_extension_module(base, extension, _COMMON)

    assert not assessment.supported
    assert "explicitly disables managed-client" in assessment.reason


def test_incompatible_common_module_execution_properties_block_certification(
    tmp_path: Path,
) -> None:
    base, extension = _common_sources(tmp_path)
    metadata = extension / "CommonModules" / "ClientPatch.xml"
    content = metadata.read_text(encoding="utf-8")
    assert content.count("<Server>false</Server>") == 1
    metadata.write_text(
        content.replace("<Server>false</Server>", "<Server>true</Server>", 1),
        encoding="utf-8",
    )

    assessment = assess_extension_module(base, extension, _COMMON)

    assert not assessment.supported
    assert assessment.binding is None
    assert "server" in assessment.reason
    assert "incompatible" in assessment.reason


def test_manager_and_arbitrary_bsl_paths_remain_explicitly_unsupported(
    tmp_path: Path,
) -> None:
    base, extension = _catalog_sources(tmp_path)
    _write(base, _MANAGER.value, "// base\n")
    _write(extension, _MANAGER.value, "// extension\n")

    manager = assess_extension_module(base, extension, _MANAGER)
    arbitrary = assess_extension_module(
        base,
        extension,
        SourcePath("Catalogs/GoldenItem/Ext/Unexpected.bsl"),
    )

    assert not manager.supported
    assert "recognized but not repository-certified" in manager.reason
    assert not arbitrary.supported
    assert "not a supported extension module shape" in arbitrary.reason


def test_preexisting_extension_same_module_path_blocks_automatic_precedence(
    tmp_path: Path,
) -> None:
    base, extension = _catalog_sources(tmp_path / "task")
    existing_root = tmp_path / "existing"
    existing_root.mkdir()
    _write(existing_root, _CATALOG.value, "// existing override\n")
    existing = ExistingExtensionInput(
        "CustomerPatch",
        existing_root,
        "fixture-existing",
        "rev-1",
    )

    assessment = assess_extension_module(
        base,
        extension,
        _CATALOG,
        preexisting_extensions=(existing,),
    )

    assert not assessment.supported
    assert assessment.binding is None
    assert "CustomerPatch" in assessment.reason
    assert "automatic precedence is not certified" in assessment.reason


def test_preexisting_conflict_blocks_fallback_for_unsupported_module_class(
    tmp_path: Path,
) -> None:
    base, extension = _catalog_sources(tmp_path / "task")
    _write(base, _MANAGER.value, "// base manager\n")
    _write(extension, _MANAGER.value, "// task extension manager\n")
    existing_root = tmp_path / "existing"
    existing_root.mkdir()
    _write(existing_root, _MANAGER.value, "// customer manager override\n")
    existing = ExistingExtensionInput(
        "CustomerPatch",
        existing_root,
        "fixture-existing",
        "rev-1",
    )

    assessment = assess_extension_module(
        base,
        extension,
        _MANAGER,
        preexisting_extensions=(existing,),
    )

    assert not assessment.supported
    assert assessment.binding is None
    assert not assessment.direct_fallback_safe
    assert "CustomerPatch" in assessment.reason
    assert "automatic precedence is not certified" in assessment.reason


def test_binding_identity_ignores_mutable_extension_bsl_but_not_mapping(
    tmp_path: Path,
) -> None:
    base, extension = _catalog_sources(tmp_path)
    first = assess_extension_module(base, extension, _CATALOG)
    assert first.binding is not None
    _write(extension, _CATALOG.value, "// authored replacement\n")

    second = assess_extension_module(base, extension, _CATALOG)

    assert second.binding is not None
    assert first.binding.extension_module_sha256 != second.binding.extension_module_sha256
    assert first.binding.identity_sha256 == second.binding.identity_sha256
