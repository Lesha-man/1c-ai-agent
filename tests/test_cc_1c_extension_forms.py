from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from integrations.cc_1c_skills.catalog import PINNED_REVISION, REVISION_MARKER
from integrations.cc_1c_skills.extension_forms import (
    ExtensionFormMaterializationFailureKind,
    PinnedExtensionFormMaterializer,
)
from integrations.extension_form_target import (
    ExtensionFormTargetBinding,
    assess_extension_form_target,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import (
    ConfigurationTarget,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)

_PARENT_UUID = "11111111-1111-4111-8111-111111111111"
_FORM_UUID = "22222222-2222-4222-8222-222222222222"
_EXT_PARENT_UUID = "33333333-3333-4333-8333-333333333333"
_EXT_FORM_UUID = "44444444-4444-4444-8444-444444444444"
_TARGET = ConfigurationTarget("Catalog", "GoldenItem")
_FORM = "ItemForm"


def _write_base(root: Path) -> None:
    parent = root / "Catalogs" / "GoldenItem.xml"
    form_meta = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
    form = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    form.parent.mkdir(parents=True)
    parent.write_text(
        f'<MetaDataObject><Catalog uuid="{_PARENT_UUID}"><Properties><Name>GoldenItem</Name>'
        "</Properties><ChildObjects><Form>ItemForm</Form></ChildObjects></Catalog></MetaDataObject>",
        encoding="utf-8",
    )
    form_meta.write_text(
        f'<MetaDataObject><Form uuid="{_FORM_UUID}"><Properties><Name>ItemForm</Name>'
        "<FormType>Managed</FormType></Properties></Form></MetaDataObject>",
        encoding="utf-8",
    )
    form.write_text("<Form><ChildItems/></Form>", encoding="utf-8")


def _write_adopted(root: Path, *, extended_form_uuid: str = _FORM_UUID) -> None:
    parent = root / "Catalogs" / "GoldenItem.xml"
    form_meta = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
    form = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    form.parent.mkdir(parents=True, exist_ok=True)
    parent.write_text(
        f'<MetaDataObject><Catalog uuid="{_EXT_PARENT_UUID}"><Properties>'
        f"<ObjectBelonging>Adopted</ObjectBelonging><Name>GoldenItem</Name>"
        f"<ExtendedConfigurationObject>{_PARENT_UUID}</ExtendedConfigurationObject>"
        "</Properties><ChildObjects><Form>ItemForm</Form></ChildObjects></Catalog></MetaDataObject>",
        encoding="utf-8",
    )
    form_meta.write_text(
        f'<MetaDataObject><Form uuid="{_EXT_FORM_UUID}"><Properties>'
        f"<ObjectBelonging>Adopted</ObjectBelonging><Name>ItemForm</Name><FormType>Managed</FormType>"
        f"<ExtendedConfigurationObject>{extended_form_uuid}</ExtendedConfigurationObject>"
        "</Properties></Form></MetaDataObject>",
        encoding="utf-8",
    )
    form.write_text("<Form><BaseForm>base</BaseForm><ChildItems/></Form>", encoding="utf-8")


def _roots(tmp_path: Path, *, adopted: bool = False) -> tuple[Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    _write_base(base)
    if adopted:
        _write_adopted(extension)
    return base, extension


def _skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    skill = root / ".claude" / "skills" / "cfe-borrow"
    scripts = skill / "scripts"
    scripts.mkdir(parents=True)
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    (skill / "SKILL.md").write_text(
        "---\nname: cfe-borrow\ndescription: Borrow objects into a 1C extension\n"
        "allowed-tools: Bash, Read\n---\nUse the validated extension borrowing tool.\n",
        encoding="utf-8",
    )
    (scripts / "cfe-borrow.ps1").write_text("# pinned fake cfe-borrow\n", encoding="utf-8")
    return root


class ScriptedRunner:
    def __init__(
        self,
        outcome: ProcessOutcome,
        mutate: Callable[[ProcessRequest], None] | None = None,
    ) -> None:
        self.outcome = outcome
        self.mutate = mutate
        self.calls: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.calls.append(request)
        if self.mutate is not None:
            self.mutate(request)
        return self.outcome


def _materialize(request: ProcessRequest) -> None:
    root = Path(request.arguments[request.arguments.index("-ExtensionPath") + 1])
    _write_adopted(root)


def _binding(base: Path, extension: Path) -> ExtensionFormTargetBinding:
    assessment = assess_extension_form_target(base, extension, _TARGET, _FORM)
    assert assessment.supported and assessment.binding is not None
    return assessment.binding


@pytest.mark.asyncio
async def test_existing_adopted_form_is_noop(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path, adopted=True)
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01))
    materializer = PinnedExtensionFormMaterializer(base, extension, _skills_root(tmp_path), runner)

    result = await materializer.ensure_adopted(_binding(base, extension))

    assert result.succeeded
    assert result.receipt is not None and result.receipt.created is False
    assert result.receipt.extension_tree_before_sha256 == result.receipt.extension_tree_after_sha256
    assert runner.calls == []


@pytest.mark.asyncio
async def test_missing_form_uses_pinned_cfe_borrow_and_attests_output(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    binding = _binding(base, extension)
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01, stdout="borrowed"), _materialize)
    materializer = PinnedExtensionFormMaterializer(base, extension, _skills_root(tmp_path), runner)

    result = await materializer.ensure_adopted(binding)

    assert result.succeeded
    assert result.receipt is not None and result.receipt.created is True
    assert result.receipt.representation.base_form_uuid == _FORM_UUID
    assert result.receipt.extension_tree_before_sha256 != result.receipt.extension_tree_after_sha256
    assert len(runner.calls) == 1
    args = runner.calls[0].arguments
    assert args[args.index("-Object") + 1] == "Catalog.GoldenItem.Form.ItemForm"
    assert args[args.index("-BorrowMainAttribute") + 1] == "Form"
    assert args[args.index("-ExtensionPath") + 1] == str(extension)
    assert args[args.index("-ConfigPath") + 1] == str(base)


@pytest.mark.asyncio
async def test_invalid_borrowed_form_is_mutated_failure(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    binding = _binding(base, extension)

    def invalid(request: ProcessRequest) -> None:
        root = Path(request.arguments[request.arguments.index("-ExtensionPath") + 1])
        _write_adopted(root, extended_form_uuid="55555555-5555-4555-8555-555555555555")

    materializer = PinnedExtensionFormMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        ScriptedRunner(ProcessOutcome(True, 0, 0.01), invalid),
    )

    result = await materializer.ensure_adopted(binding)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.MUTATED


@pytest.mark.asyncio
async def test_unconfirmed_borrow_is_unknown_and_requires_reconciliation(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    binding = _binding(base, extension)
    materializer = PinnedExtensionFormMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        ScriptedRunner(
            ProcessOutcome(True, None, 0.01, timed_out=True, termination_confirmed=False),
            _materialize,
        ),
    )

    result = await materializer.ensure_adopted(binding)

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is ExtensionFormMaterializationFailureKind.UNKNOWN_STATE
    assert result.failure.mutation_state is MutationState.UNKNOWN
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION


@pytest.mark.asyncio
async def test_logical_base_mutation_is_never_accepted(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    binding = _binding(base, extension)

    def mutate_both(request: ProcessRequest) -> None:
        _materialize(request)
        base_root = Path(request.arguments[request.arguments.index("-ConfigPath") + 1])
        form = base_root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
        form.write_text(form.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    materializer = PinnedExtensionFormMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        ScriptedRunner(ProcessOutcome(True, 0, 0.01), mutate_both),
    )

    result = await materializer.ensure_adopted(binding)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "logical base" in result.failure.message
