from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from agent.change_policy import MutationTarget
from integrations.cc_1c_skills.extension_forms import (
    ExtensionFormMaterializationFailure,
    ExtensionFormMaterializationFailureKind,
    ExtensionFormMaterializationReceipt,
    ExtensionFormMaterializationResult,
)
from integrations.change_mode_tools import ChangeModeOneCTools, ExtensionFormMaterializer
from integrations.extension_form_target import ExtensionFormTargetBinding
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from integrations.form_extension_policy import FormExtensionEvidence
from integrations.onec_extension import OneCExtensionAdapter
from integrations.runtime_tools import ProductOneCTools
from tools.forms import FormToolProvenance, FormToolScript
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationState,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.workspace import WorkspacePath

TARGET = ConfigurationTarget("Catalog", "GoldenItem")
FORM_PATH = SourcePath("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml")
PARENT_UUID = "11111111-1111-4111-8111-111111111111"
FORM_UUID = "22222222-2222-4222-8222-222222222222"
EXT_FORM_UUID = "33333333-3333-4333-8333-333333333333"


class FakeMaterializer:
    def __init__(self, result: ExtensionFormMaterializationResult) -> None:
        self.result = result
        self.calls = 0

    async def ensure_adopted(self, *args: Any, **kwargs: Any) -> ExtensionFormMaterializationResult:
        del args, kwargs
        self.calls += 1
        return self.result


class WritingMaterializer(FakeMaterializer):
    def __init__(
        self,
        result: ExtensionFormMaterializationResult,
        root: Path,
    ) -> None:
        super().__init__(result)
        self.root = root

    async def ensure_adopted(self, *args: Any, **kwargs: Any) -> ExtensionFormMaterializationResult:
        result = await super().ensure_adopted(*args, **kwargs)
        configuration = self.root / "Configuration.xml"
        object_xml = self.root / "Catalogs" / "GoldenItem.xml"
        form_metadata = self.root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
        form = self.root.joinpath(*WorkspacePath(FORM_PATH.value).parts)
        form.parent.mkdir(parents=True, exist_ok=True)
        configuration.write_text("<Configuration/>", encoding="utf-8")
        object_xml.parent.mkdir(parents=True, exist_ok=True)
        object_xml.write_text("<Catalog/>", encoding="utf-8")
        form_metadata.write_text("<Form/>", encoding="utf-8")
        form.write_text("<Form><BaseForm/></Form>", encoding="utf-8")
        module = form.parent / "Form" / "Module.bsl"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_bytes(b"\xef\xbb\xbf")
        return result


class FakeExtension:
    def __init__(self, mutate: Callable[[], None] | None = None) -> None:
        self.dump_calls = 0
        self.mutate = mutate

    async def dump_objects(
        self,
        targets: Any,
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del controls
        self.dump_calls += 1
        assert tuple(targets) == (TARGET,)
        if self.mutate is not None:
            self.mutate()
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.01,
            scope,
            value=(SourcePath("Catalogs/GoldenItem.xml"),),
            affected_resources=scope.resources,
        )


def _workspace(tmp_path: Path, *, with_form: bool) -> ExtensionScopedRuntimeWorkspace:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    if with_form:
        form = extension / FORM_PATH.value
        form.parent.mkdir(parents=True)
        form.write_text("<Form><BaseForm>base</BaseForm></Form>", encoding="utf-8")
    workspace = ExtensionScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    return workspace


def _binding() -> ExtensionFormTargetBinding:
    return ExtensionFormTargetBinding(
        TARGET,
        "ItemForm",
        "a" * 64,
        PARENT_UUID,
        FORM_UUID,
    )


def _receipt(*, created: bool) -> ExtensionFormMaterializationReceipt:
    binding = _binding()
    return ExtensionFormMaterializationReceipt(
        binding,
        FormExtensionEvidence(
            binding.base_representation_sha256,
            "b" * 64,
            FORM_UUID,
            EXT_FORM_UUID,
        ),
        created,
        "c" * 64,
        "d" * 64,
        "e" * 64 if created else "d" * 64,
        FormToolProvenance(
            "Nikolay-Shirokov/cc-1c-skills",
            "f" * 40,
            (
                FormToolScript(
                    "cfe-borrow",
                    ".claude/skills/cfe-borrow/scripts/cfe-borrow.ps1",
                    "1" * 64,
                ),
            ),
        ),
    )


def _tools(
    tmp_path: Path,
    materializer: FakeMaterializer,
    extension: FakeExtension,
    *,
    with_form: bool,
) -> tuple[ChangeModeOneCTools, ExtensionScopedRuntimeWorkspace]:
    workspace = _workspace(tmp_path, with_form=with_form)
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    return tools, workspace


@pytest.mark.asyncio
async def test_first_extension_form_dump_materializes_without_designer_redump(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path, with_form=False)
    materializer = WritingMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=True),
        ),
        workspace.extension_root,
    )
    extension = FakeExtension()
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.succeeded
    assert result.value == (FORM_PATH,)
    assert result.affected_resources == scope.resources
    assert any(item.code == "extension.form.materialized" for item in result.diagnostics)
    assert materializer.calls == 1
    assert extension.dump_calls == 0


@pytest.mark.asyncio
async def test_created_form_rejects_non_empty_adoption_module(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, with_form=False)

    class NonEmptyModuleMaterializer(WritingMaterializer):
        async def ensure_adopted(
            self,
            *args: Any,
            **kwargs: Any,
        ) -> ExtensionFormMaterializationResult:
            result = await super().ensure_adopted(*args, **kwargs)
            form = self.root.joinpath(*WorkspacePath(FORM_PATH.value).parts)
            module = form.parent / "Form" / "Module.bsl"
            module.write_text("Procedure Unsafe()\nEndProcedure", encoding="utf-8")
            return result

    materializer = NonEmptyModuleMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=True),
        ),
        workspace.extension_root,
    )
    extension = FakeExtension()
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert "non-empty form Module.bsl" in result.failure.message
    assert extension.dump_calls == 0


@pytest.mark.asyncio
async def test_existing_adopted_form_uses_designer_then_revalidates_policy(
    tmp_path: Path,
) -> None:
    materializer = FakeMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=False),
        )
    )
    extension = FakeExtension()
    tools, workspace = _tools(tmp_path, materializer, extension, with_form=True)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.succeeded
    assert result.value == (FORM_PATH,)
    assert any(
        item.evidence_id == "extension-form-materializer:" + "1" * 16 for item in result.evidence
    )
    assert materializer.calls == 2
    assert extension.dump_calls == 1
    snapshot = workspace.create_attempt_snapshot()
    form = workspace.extension_root.joinpath(*WorkspacePath(FORM_PATH.value).parts)
    manifest_path = WorkspacePath(f"extension/{FORM_PATH.value}")
    assert snapshot.by_path()[manifest_path].sha256 == hashlib.sha256(form.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_existing_form_dump_rejects_unrelated_extension_churn(tmp_path: Path) -> None:
    materializer = FakeMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=False),
        )
    )
    workspace = _workspace(tmp_path, with_form=True)

    def mutate() -> None:
        unrelated = workspace.extension_root / "Catalogs" / "GoldenItem" / "Forms" / "Unrelated.xml"
        unrelated.write_text("<Form/>", encoding="utf-8")

    extension = FakeExtension(mutate)
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert "Unrelated.xml" in result.failure.message
    assert materializer.calls == 1
    assert extension.dump_calls == 1


@pytest.mark.asyncio
async def test_post_dump_revalidation_must_be_read_only(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, with_form=True)

    class MutatingSecondValidation(FakeMaterializer):
        async def ensure_adopted(
            self,
            *args: Any,
            **kwargs: Any,
        ) -> ExtensionFormMaterializationResult:
            result = await super().ensure_adopted(*args, **kwargs)
            if self.calls == 2:
                unrelated = workspace.extension_root / "Unrelated.xml"
                unrelated.write_text("changed", encoding="utf-8")
            return result

    materializer = MutatingSecondValidation(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=False),
        )
    )
    extension = FakeExtension()
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert "reported no mutation" in result.failure.message
    assert materializer.calls == 2
    assert extension.dump_calls == 1


@pytest.mark.asyncio
async def test_failed_materializer_mutation_is_observed_from_workspace(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, with_form=False)

    class MutatingFailureMaterializer(FakeMaterializer):
        async def ensure_adopted(
            self,
            *args: Any,
            **kwargs: Any,
        ) -> ExtensionFormMaterializationResult:
            result = await super().ensure_adopted(*args, **kwargs)
            unrelated = workspace.extension_root / "Unrelated.xml"
            unrelated.write_text("changed", encoding="utf-8")
            return result

    materializer = MutatingFailureMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.FAILED,
            0.01,
            _binding(),
            failure=ExtensionFormMaterializationFailure(
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                "reported validation failure",
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )
    )
    extension = FakeExtension()
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.affected_resources == scope.resources
    assert extension.dump_calls == 0


@pytest.mark.asyncio
async def test_post_dump_failure_preserves_prior_dump_mutation(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, with_form=True)
    first = ExtensionFormMaterializationResult(
        OperationStatus.SUCCEEDED,
        0.01,
        _binding(),
        receipt=_receipt(created=False),
    )
    second = ExtensionFormMaterializationResult(
        OperationStatus.FAILED,
        0.02,
        _binding(),
        failure=ExtensionFormMaterializationFailure(
            ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
            "post-dump validation failed",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )

    class SequencedMaterializer(FakeMaterializer):
        async def ensure_adopted(
            self,
            *args: Any,
            **kwargs: Any,
        ) -> ExtensionFormMaterializationResult:
            del args, kwargs
            self.calls += 1
            return first if self.calls == 1 else second

    def mutate() -> None:
        form = workspace.extension_root.joinpath(*WorkspacePath(FORM_PATH.value).parts)
        form.write_text("<Form><BaseForm>dumped</BaseForm></Form>", encoding="utf-8")

    materializer = SequencedMaterializer(first)
    extension = FakeExtension(mutate)
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.affected_resources == scope.resources
    assert materializer.calls == 2
    assert extension.dump_calls == 1


@pytest.mark.asyncio
async def test_created_form_receipt_without_workspace_mutation_is_rejected(
    tmp_path: Path,
) -> None:
    materializer = FakeMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=True),
        )
    )
    extension = FakeExtension()
    tools, _workspace_ref = _tools(tmp_path, materializer, extension, with_form=False)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.NOT_MUTATED
    assert "without a workspace diff" in result.failure.message
    assert extension.dump_calls == 0


@pytest.mark.asyncio
async def test_form_materialization_rejects_unrelated_extension_churn(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path, with_form=False)

    class UnrelatedWritingMaterializer(WritingMaterializer):
        async def ensure_adopted(
            self,
            *args: Any,
            **kwargs: Any,
        ) -> ExtensionFormMaterializationResult:
            result = await super().ensure_adopted(*args, **kwargs)
            unrelated = self.root / "Catalogs" / "GoldenItem" / "Forms" / "Unrelated.xml"
            unrelated.write_text("<Form/>", encoding="utf-8")
            return result

    materializer = UnrelatedWritingMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=True),
        ),
        workspace.extension_root,
    )
    extension = FakeExtension()
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert "Unrelated.xml" in result.failure.message
    assert extension.dump_calls == 0


@pytest.mark.asyncio
async def test_first_extension_form_materialization_is_fully_rollbackable(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path, with_form=False)
    materializer = WritingMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            0.01,
            _binding(),
            receipt=_receipt(created=True),
        ),
        workspace.extension_root,
    )
    extension = FakeExtension()
    tools = ChangeModeOneCTools(
        cast(ProductOneCTools, object()),
        cast(OneCExtensionAdapter, extension),
        workspace,
        extension_form_materializer=cast(ExtensionFormMaterializer, materializer),
        extension_form_binding=lambda target: _binding() if target == TARGET else None,
    )
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.succeeded
    assert (workspace.extension_root / "Configuration.xml").is_file()
    assert (workspace.extension_root / "Catalogs" / "GoldenItem.xml").is_file()
    assert workspace.extension_root.joinpath(*WorkspacePath(FORM_PATH.value).parts).is_file()

    workspace.rollback_task()

    assert not (workspace.extension_root / "Configuration.xml").exists()
    assert not (workspace.extension_root / "Catalogs" / "GoldenItem.xml").exists()
    assert not workspace.extension_root.joinpath(*WorkspacePath(FORM_PATH.value).parts).exists()


@pytest.mark.asyncio
async def test_mutated_form_materialization_validation_failure_is_dump_failure(
    tmp_path: Path,
) -> None:
    materializer = FakeMaterializer(
        ExtensionFormMaterializationResult(
            OperationStatus.FAILED,
            0.01,
            _binding(),
            failure=ExtensionFormMaterializationFailure(
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                "borrowed form has invalid adoption identity",
                Retryability.AFTER_RECONCILIATION,
                MutationState.MUTATED,
            ),
        )
    )
    extension = FakeExtension()
    tools, _workspace_ref = _tools(tmp_path, materializer, extension, with_form=False)
    scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await tools.dump_objects((TARGET,), scope)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.DUMP
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.affected_resources == scope.resources
    assert extension.dump_calls == 0
