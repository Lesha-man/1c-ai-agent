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

_COMMON = SourcePath("CommonModules/ClientPatch/Ext/Module.bsl")
_CATALOG = SourcePath("Catalogs/GoldenItem/Ext/ObjectModule.bsl")
_MANAGER = SourcePath("Catalogs/GoldenItem/Ext/ManagerModule.bsl")
_FORM = SourcePath("Documents/Order/Forms/Main/Ext/Form/Module.bsl")
_BASE_COMMON_UUID = "11111111-1111-4111-8111-111111111111"
_EXTENSION_COMMON_UUID = "22222222-2222-4222-8222-222222222222"
_OTHER_UUID = "33333333-3333-4333-8333-333333333333"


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


def test_binding_rejects_uncertified_or_mismatched_source_shape() -> None:
    with pytest.raises(ValueError, match="repository-certified source shape"):
        ExtensionModuleBinding(
            _CATALOG,
            _CATALOG,
            ExtensionModuleClass.CATALOG_OBJECT,
            "a" * 64,
            "b" * 64,
            "c" * 64,
            "d" * 64,
            _BASE_COMMON_UUID,
            _EXTENSION_COMMON_UUID,
        )
    with pytest.raises(ValueError, match="repository-certified source shape"):
        ExtensionModuleBinding(
            _MANAGER,
            _MANAGER,
            ExtensionModuleClass.CATALOG_MANAGER,
            "a" * 64,
            "b" * 64,
        )
    with pytest.raises(ValueError, match="repository-certified source shape"):
        ExtensionModuleBinding(
            _CATALOG,
            _CATALOG,
            ExtensionModuleClass.COMMON_MODULE,
            "a" * 64,
            "b" * 64,
            "c" * 64,
            "d" * 64,
            _BASE_COMMON_UUID,
            _EXTENSION_COMMON_UUID,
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


def test_adopted_uuid_mismatch_blocks_common_module(tmp_path: Path) -> None:
    base, extension = _common_sources(tmp_path)
    _write(
        extension,
        "CommonModules/ClientPatch.xml",
        _metadata_xml(
            "CommonModule",
            "ClientPatch",
            _EXTENSION_COMMON_UUID,
            adopted_from=_OTHER_UUID,
            client_managed_application=True,
        ),
    )

    assessment = assess_extension_module(base, extension, _COMMON)

    assert not assessment.supported
    assert assessment.binding is None
    assert "ExtendedConfigurationObject" in assessment.reason
    assert not assessment.direct_fallback_safe


def test_noncanonical_metadata_uuid_fails_closed(tmp_path: Path) -> None:
    base, extension = _common_sources(tmp_path)
    _write(
        extension,
        "CommonModules/ClientPatch.xml",
        _metadata_xml(
            "CommonModule",
            "ClientPatch",
            "not-a-uuid",
            adopted_from=_BASE_COMMON_UUID,
            client_managed_application=True,
        ),
    )

    assessment = assess_extension_module(base, extension, _COMMON)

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


def test_catalog_form_manager_and_arbitrary_paths_remain_explicitly_unsupported(
    tmp_path: Path,
) -> None:
    catalog = assess_extension_module(tmp_path / "base", tmp_path / "ext", _CATALOG)
    manager = assess_extension_module(tmp_path / "base", tmp_path / "ext", _MANAGER)
    form = assess_extension_module(tmp_path / "base", tmp_path / "ext", _FORM)
    arbitrary = assess_extension_module(
        tmp_path / "base",
        tmp_path / "ext",
        SourcePath("Catalogs/GoldenItem/Ext/Unexpected.bsl"),
    )

    for assessment in (catalog, manager, form):
        assert not assessment.supported
        assert assessment.binding is None
        assert "recognized but not repository-certified" in assessment.reason
    assert not arbitrary.supported
    assert "not a supported extension module shape" in arbitrary.reason


def test_preexisting_extension_same_common_module_blocks_automatic_precedence(
    tmp_path: Path,
) -> None:
    base, extension = _common_sources(tmp_path / "task")
    existing_root = tmp_path / "existing"
    existing_root.mkdir()
    _write(existing_root, _COMMON.value, "// existing override\n")
    existing = ExistingExtensionInput(
        "CustomerPatch",
        existing_root,
        "fixture-existing",
        "rev-1",
    )

    assessment = assess_extension_module(
        base,
        extension,
        _COMMON,
        preexisting_extensions=(existing,),
    )

    assert not assessment.supported
    assert assessment.binding is None
    assert not assessment.direct_fallback_safe
    assert "CustomerPatch" in assessment.reason
    assert "automatic precedence is not certified" in assessment.reason


def test_preexisting_conflict_blocks_fallback_for_unsupported_module_class(
    tmp_path: Path,
) -> None:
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
        tmp_path / "base",
        tmp_path / "extension",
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
    base, extension = _common_sources(tmp_path)
    first = assess_extension_module(base, extension, _COMMON)
    assert first.binding is not None
    _write(extension, _COMMON.value, "// authored replacement\n")

    second = assess_extension_module(base, extension, _COMMON)

    assert second.binding is not None
    assert first.binding.extension_module_sha256 != second.binding.extension_module_sha256
    assert first.binding.identity_sha256 == second.binding.identity_sha256
