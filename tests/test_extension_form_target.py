from __future__ import annotations

from pathlib import Path

from integrations.effective_configuration import ExistingExtensionInput
from integrations.extension_form_target import assess_extension_form_target
from tools.onec import ConfigurationTarget

TARGET = ConfigurationTarget("Catalog", "GoldenItem")
FORM = "ItemForm"
BASE_PARENT_UUID = "11111111-1111-4111-8111-111111111111"
BASE_FORM_UUID = "22222222-2222-4222-8222-222222222222"
EXT_PARENT_UUID = "33333333-3333-4333-8333-333333333333"
EXT_FORM_UUID = "44444444-4444-4444-8444-444444444444"


def _write_base(root: Path) -> None:
    parent = root / "Catalogs" / "GoldenItem.xml"
    form_meta = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
    form = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    form.parent.mkdir(parents=True)
    parent.write_text(
        f"""<MetaDataObject><Catalog uuid="{BASE_PARENT_UUID}"><Properties><Name>GoldenItem</Name></Properties><ChildObjects><Form>ItemForm</Form></ChildObjects></Catalog></MetaDataObject>""",
        encoding="utf-8",
    )
    form_meta.write_text(
        f"""<MetaDataObject><Form uuid="{BASE_FORM_UUID}"><Properties><Name>ItemForm</Name><FormType>Managed</FormType></Properties></Form></MetaDataObject>""",
        encoding="utf-8",
    )
    form.write_text("<Form><ChildItems/></Form>", encoding="utf-8")


def _write_adopted(root: Path) -> None:
    parent = root / "Catalogs" / "GoldenItem.xml"
    form_meta = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
    form = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    form.parent.mkdir(parents=True)
    parent.write_text(
        f"""<MetaDataObject><Catalog uuid="{EXT_PARENT_UUID}"><Properties><ObjectBelonging>Adopted</ObjectBelonging><Name>GoldenItem</Name><ExtendedConfigurationObject>{BASE_PARENT_UUID}</ExtendedConfigurationObject></Properties><ChildObjects><Form>ItemForm</Form></ChildObjects></Catalog></MetaDataObject>""",
        encoding="utf-8",
    )
    form_meta.write_text(
        f"""<MetaDataObject><Form uuid="{EXT_FORM_UUID}"><Properties><ObjectBelonging>Adopted</ObjectBelonging><Name>ItemForm</Name><FormType>Managed</FormType><ExtendedConfigurationObject>{BASE_FORM_UUID}</ExtendedConfigurationObject></Properties></Form></MetaDataObject>""",
        encoding="utf-8",
    )
    form.write_text("<Form><BaseForm>base</BaseForm><ChildItems/></Form>", encoding="utf-8")


def test_form_target_can_be_bound_before_pinned_adoption(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    _write_base(base)

    assessment = assess_extension_form_target(base, extension, TARGET, FORM)

    assert assessment.supported
    assert not assessment.representation_present
    assert assessment.binding is not None
    assert assessment.binding.target == TARGET
    assert assessment.binding.form_name == FORM
    assert assessment.binding.base_parent_uuid == BASE_PARENT_UUID
    assert assessment.binding.base_form_uuid == BASE_FORM_UUID


def test_form_target_accepts_only_attested_adopted_representation(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    _write_base(base)
    _write_adopted(extension)

    assessment = assess_extension_form_target(base, extension, TARGET, FORM)

    assert assessment.supported
    assert assessment.representation_present
    assert assessment.binding is not None


def test_preexisting_extension_form_conflict_blocks_extension_target(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    customer = tmp_path / "customer"
    base.mkdir()
    extension.mkdir()
    _write_base(base)
    conflict = customer / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("<Form/>", encoding="utf-8")
    existing = ExistingExtensionInput("CustomerPatch", customer, "fixture", "rev")

    assessment = assess_extension_form_target(
        base,
        extension,
        TARGET,
        FORM,
        preexisting_extensions=(existing,),
    )

    assert not assessment.supported
    assert not assessment.direct_fallback_safe
    assert "CustomerPatch" in assessment.reason


def test_invalid_existing_task_extension_form_fails_closed(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    _write_base(base)
    _write_adopted(extension)
    form_meta = extension / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
    form_meta.write_text(
        f"""<MetaDataObject><Form uuid="{EXT_FORM_UUID}"><Properties><ObjectBelonging>Adopted</ObjectBelonging><Name>ItemForm</Name><FormType>Managed</FormType><ExtendedConfigurationObject>55555555-5555-4555-8555-555555555555</ExtendedConfigurationObject></Properties></Form></MetaDataObject>""",
        encoding="utf-8",
    )

    assessment = assess_extension_form_target(base, extension, TARGET, FORM)

    assert not assessment.supported
    assert not assessment.direct_fallback_safe
    assert "does not map to the logical base form UUID" in assessment.reason
