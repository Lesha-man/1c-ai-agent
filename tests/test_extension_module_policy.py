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
_FORM = SourcePath("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form/Module.bsl")
_BASE_COMMON_UUID = "11111111-1111-4111-8111-111111111111"
_EXTENSION_COMMON_UUID = "22222222-2222-4222-8222-222222222222"
_BASE_CATALOG_UUID = "33333333-3333-4333-8333-333333333333"
_EXTENSION_CATALOG_UUID = "44444444-4444-4444-8444-444444444444"
_BASE_FORM_UUID = "55555555-5555-4555-8555-555555555555"
_EXTENSION_FORM_UUID = "66666666-6666-4666-8666-666666666666"


def _metadata_xml(
    kind: str,
    name: str,
    uuid: str,
    *,
    adopted_from: str | None = None,
    client_managed_application: bool | None = None,
    forms: tuple[str, ...] = (),
    form_type: str | None = None,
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
    if form_type is not None:
        properties.append(f"<FormType>{form_type}</FormType>")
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
    children = "".join(f"<Form>{item}</Form>" for item in forms)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" version="2.17">\n'
        f'  <{kind} uuid="{uuid}">\n'
        "    <InternalInfo/>\n"
        "    <Properties>" + "".join(properties) + "</Properties>\n"
        f"    <ChildObjects>{children}</ChildObjects>\n"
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


def _form_sources(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir(parents=True)
    extension.mkdir(parents=True)
    _write(
        base,
        "Catalogs/GoldenItem.xml",
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _BASE_CATALOG_UUID,
            forms=("ItemForm",),
        ),
    )
    _write(
        extension,
        "Catalogs/GoldenItem.xml",
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _EXTENSION_CATALOG_UUID,
            adopted_from=_BASE_CATALOG_UUID,
            forms=("ItemForm",),
        ),
    )
    _write(
        base,
        "Catalogs/GoldenItem/Forms/ItemForm.xml",
        _metadata_xml(
            "Form",
            "ItemForm",
            _BASE_FORM_UUID,
            form_type="Managed",
        ),
    )
    _write(
        extension,
        "Catalogs/GoldenItem/Forms/ItemForm.xml",
        _metadata_xml(
            "Form",
            "ItemForm",
            _EXTENSION_FORM_UUID,
            adopted_from=_BASE_FORM_UUID,
            form_type="Managed",
        ),
    )
    _write(
        base,
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        '<Form xmlns="http://v8.1c.ru/8.3/xcf/logform" version="2.17"><ChildItems/></Form>',
    )
    _write(
        extension,
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        '<Form xmlns="http://v8.1c.ru/8.3/xcf/logform" version="2.17">'
        '<BaseForm version="2.17"><ChildItems/></BaseForm></Form>',
    )
    _write(
        base,
        _FORM.value,
        "&НаКлиенте\nПроцедура ПриОткрытии(Отказ)\nКонецПроцедуры\n",
    )
    _write(
        extension,
        _FORM.value,
        "&НаКлиенте\nПроцедура OneCAI_ПриОткрытии(Отказ)\nКонецПроцедуры\n",
    )
    return base, extension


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
            _FORM,
            _FORM,
            ExtensionModuleClass.COMMON_MODULE,
            "a" * 64,
            "b" * 64,
            "c" * 64,
            "d" * 64,
            _BASE_FORM_UUID,
            _EXTENSION_FORM_UUID,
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


def test_form_module_binding_requires_complete_adopted_form_representation(
    tmp_path: Path,
) -> None:
    base, extension = _form_sources(tmp_path)

    assessment = assess_extension_module(base, extension, _FORM)

    assert assessment.supported
    binding = assessment.binding
    assert binding is not None
    assert binding.module_class is ExtensionModuleClass.FORM_MODULE
    assert binding.logical_source == _FORM
    assert binding.physical_source == _FORM
    assert binding.base_object_uuid == _BASE_FORM_UUID
    assert binding.extension_object_uuid == _EXTENSION_FORM_UUID
    assert binding.base_metadata_sha256 != binding.extension_metadata_sha256


def test_catalog_object_module_remains_fail_closed_under_safe_attachment_policy(
    tmp_path: Path,
) -> None:
    base, extension = _catalog_sources(tmp_path)

    assessment = assess_extension_module(base, extension, _CATALOG)

    assert not assessment.supported
    assert assessment.binding is None
    assert "recognized but not repository-certified" in assessment.reason


def test_form_parent_adoption_mismatch_fails_closed(tmp_path: Path) -> None:
    base, extension = _form_sources(tmp_path)
    _write(
        extension,
        "Catalogs/GoldenItem.xml",
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _EXTENSION_CATALOG_UUID,
            adopted_from=_BASE_COMMON_UUID,
            forms=("ItemForm",),
        ),
    )

    assessment = assess_extension_module(base, extension, _FORM)

    assert not assessment.supported
    assert assessment.binding is None
    assert "owner does not map" in assessment.reason
    assert not assessment.direct_fallback_safe


def test_form_uuid_mismatch_fails_closed(tmp_path: Path) -> None:
    base, extension = _form_sources(tmp_path)
    _write(
        extension,
        "Catalogs/GoldenItem/Forms/ItemForm.xml",
        _metadata_xml(
            "Form",
            "ItemForm",
            _EXTENSION_FORM_UUID,
            adopted_from=_BASE_COMMON_UUID,
            form_type="Managed",
        ),
    )

    assessment = assess_extension_module(base, extension, _FORM)

    assert not assessment.supported
    assert assessment.binding is None
    assert "logical base form UUID" in assessment.reason
    assert not assessment.direct_fallback_safe


def test_missing_adopted_base_form_wrapper_allows_explicit_direct_fallback(
    tmp_path: Path,
) -> None:
    base, extension = _form_sources(tmp_path)
    (extension / "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml").unlink()

    assessment = assess_extension_module(base, extension, _FORM)

    assert not assessment.supported
    assert assessment.binding is None
    assert assessment.direct_fallback_safe
    assert "form representation is absent" in assessment.reason


def test_adopted_form_without_baseform_wrapper_fails_closed(tmp_path: Path) -> None:
    base, extension = _form_sources(tmp_path)
    _write(
        extension,
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        '<Form xmlns="http://v8.1c.ru/8.3/xcf/logform" version="2.17"><ChildItems/></Form>',
    )

    assessment = assess_extension_module(base, extension, _FORM)

    assert not assessment.supported
    assert assessment.binding is None
    assert "BaseForm" in assessment.reason
    assert not assessment.direct_fallback_safe


def test_noncanonical_form_uuid_fails_closed(tmp_path: Path) -> None:
    base, extension = _form_sources(tmp_path)
    _write(
        extension,
        "Catalogs/GoldenItem/Forms/ItemForm.xml",
        _metadata_xml(
            "Form",
            "ItemForm",
            "not-a-uuid",
            adopted_from=_BASE_FORM_UUID,
            form_type="Managed",
        ),
    )

    assessment = assess_extension_module(base, extension, _FORM)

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


def test_preexisting_extension_form_representation_blocks_automatic_precedence(
    tmp_path: Path,
) -> None:
    base, extension = _form_sources(tmp_path / "task")
    existing_root = tmp_path / "existing"
    existing_root.mkdir()
    _write(
        existing_root,
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        "<Form/>",
    )
    existing = ExistingExtensionInput(
        "CustomerPatch",
        existing_root,
        "fixture-existing",
        "rev-1",
    )

    assessment = assess_extension_module(
        base,
        extension,
        _FORM,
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


def test_form_binding_identity_ignores_mutable_extension_bsl_but_not_representation(
    tmp_path: Path,
) -> None:
    base, extension = _form_sources(tmp_path)
    first = assess_extension_module(base, extension, _FORM)
    assert first.binding is not None
    _write(extension, _FORM.value, "// authored replacement\n")

    second = assess_extension_module(base, extension, _FORM)

    assert second.binding is not None
    assert first.binding.extension_module_sha256 != second.binding.extension_module_sha256
    assert first.binding.identity_sha256 == second.binding.identity_sha256

    form_xml = extension / "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
    form_xml.write_text(
        form_xml.read_text(encoding="utf-8").replace(
            "<ChildItems/>",
            "<ChildItems><LabelDecoration name=\"Unexpected\"/></ChildItems>",
            1,
        ),
        encoding="utf-8",
    )
    third = assess_extension_module(base, extension, _FORM)

    assert third.binding is not None
    assert third.binding.identity_sha256 != second.binding.identity_sha256
