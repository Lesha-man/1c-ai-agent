from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from integrations.cc_1c_skills.catalog import PINNED_REVISION, REVISION_MARKER
from integrations.cc_1c_skills.extension_metadata import (
    ExtensionMetadataMaterializationFailureKind,
    PinnedExtensionMetadataMaterializer,
)
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.onec import (
    ConfigurationTarget,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)

_BASE_UUID = "11111111-1111-1111-1111-111111111111"
_EXTENSION_UUID = "22222222-2222-2222-2222-222222222222"


def _metadata_xml(
    *,
    adopted: bool = False,
    extended_uuid: str | None = None,
    uuid: str = _BASE_UUID,
) -> str:
    ownership = ""
    if adopted:
        ownership += "<ObjectBelonging>Adopted</ObjectBelonging>"
    if extended_uuid is not None:
        ownership += (
            f"<ExtendedConfigurationObject>{extended_uuid}</ExtendedConfigurationObject>"
        )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog uuid="{uuid}">
    <Properties><Name>GoldenItem</Name>{ownership}</Properties>
    <ChildObjects />
  </Catalog>
</MetaDataObject>
"""


def _roots(tmp_path: Path, *, adopted: bool = False) -> tuple[Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base_target = base / "Catalogs" / "GoldenItem.xml"
    base_target.parent.mkdir(parents=True)
    base_target.write_text(_metadata_xml(), encoding="utf-8")
    extension.mkdir()
    if adopted:
        _write_adopted(extension)
    return base, extension


def _write_adopted(extension: Path) -> None:
    target = extension / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        _metadata_xml(
            adopted=True,
            extended_uuid=_BASE_UUID,
            uuid=_EXTENSION_UUID,
        ),
        encoding="utf-8",
    )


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
    (scripts / "cfe-borrow.ps1").write_text(
        "# pinned fake cfe-borrow for unit tests\n",
        encoding="utf-8",
    )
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

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.calls.append(request)
        if self.mutate is not None:
            self.mutate(request)
        return self.outcome


def _materialize_from_request(request: ProcessRequest) -> None:
    args = request.arguments
    extension = Path(args[args.index("-ExtensionPath") + 1])
    _write_adopted(extension)


_TARGET = ConfigurationTarget("Catalog", "GoldenItem")


@pytest.mark.asyncio
async def test_existing_adopted_representation_is_noop(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path, adopted=True)
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01))
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.succeeded
    assert result.receipt is not None
    assert result.receipt.created is False
    assert (
        result.receipt.extension_tree_before_sha256
        == result.receipt.extension_tree_after_sha256
    )
    assert result.receipt.provenance.skill_id == "cfe-borrow"
    assert runner.calls == []


@pytest.mark.asyncio
async def test_missing_representation_uses_only_pinned_cfe_borrow_and_attests_output(
    tmp_path: Path,
) -> None:
    base, extension = _roots(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, 0, 0.01, stdout="borrowed"),
        _materialize_from_request,
    )
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.succeeded
    assert result.receipt is not None
    assert result.receipt.created is True
    assert result.receipt.binding.base_object_uuid == _BASE_UUID
    assert result.receipt.binding.extension_object_uuid == _EXTENSION_UUID
    assert (
        result.receipt.extension_tree_before_sha256
        != result.receipt.extension_tree_after_sha256
    )
    assert len(runner.calls) == 1
    arguments = runner.calls[0].arguments
    assert arguments[arguments.index("-Object") + 1] == "Catalog.GoldenItem"
    assert arguments[arguments.index("-ExtensionPath") + 1] == str(extension)
    assert arguments[arguments.index("-ConfigPath") + 1] == str(base)
    assert result.diagnostics and result.diagnostics[0].code == "cfe-borrow-stdout"


@pytest.mark.asyncio
async def test_success_without_valid_adopted_output_fails_closed(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)

    def write_plain_object(request: ProcessRequest) -> None:
        args = request.arguments
        root = Path(args[args.index("-ExtensionPath") + 1])
        target = root / "Catalogs" / "GoldenItem.xml"
        target.parent.mkdir(parents=True)
        target.write_text(_metadata_xml(uuid=_EXTENSION_UUID), encoding="utf-8")

    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01), write_plain_object)
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert (
        result.failure.kind
        is ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION
    )
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.MUTATED


@pytest.mark.asyncio
async def test_unconfirmed_borrow_termination_is_unknown_state(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(
            True,
            None,
            0.01,
            timed_out=True,
            termination_confirmed=False,
        ),
        _materialize_from_request,
    )
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert (
        result.failure.kind
        is ExtensionMetadataMaterializationFailureKind.UNKNOWN_STATE
    )
    assert result.failure.mutation_state is MutationState.UNKNOWN
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION


@pytest.mark.asyncio
async def test_confirmed_timeout_classifies_observed_extension_mutation(
    tmp_path: Path,
) -> None:
    base, extension = _roots(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, None, 0.01, timed_out=True),
        _materialize_from_request,
    )
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is ExtensionMetadataMaterializationFailureKind.TIMEOUT
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION


@pytest.mark.asyncio
async def test_unexpected_base_mutation_is_never_accepted(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)

    def mutate_both(request: ProcessRequest) -> None:
        _materialize_from_request(request)
        args = request.arguments
        base_root = Path(args[args.index("-ConfigPath") + 1])
        target = base_root / "Catalogs" / "GoldenItem.xml"
        target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01), mutate_both)
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert (
        result.failure.kind
        is ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION
    )
    assert "logical base" in result.failure.message
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.MUTATED


@pytest.mark.asyncio
async def test_base_only_mutation_is_reported_as_mutated(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)

    def mutate_base_only(request: ProcessRequest) -> None:
        args = request.arguments
        base_root = Path(args[args.index("-ConfigPath") + 1])
        target = base_root / "Catalogs" / "GoldenItem.xml"
        target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01), mutate_base_only)
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert (
        result.failure.kind
        is ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION
    )
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION


@pytest.mark.asyncio
async def test_malformed_existing_representation_does_not_get_overwritten(
    tmp_path: Path,
) -> None:
    base, extension = _roots(tmp_path)
    target = extension / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True)
    target.write_text(_metadata_xml(uuid=_EXTENSION_UUID), encoding="utf-8")
    before = target.read_bytes()
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01), _materialize_from_request)
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert (
        result.failure.kind
        is ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION
    )
    assert target.read_bytes() == before
    assert runner.calls == []


@pytest.mark.asyncio
async def test_tampered_borrow_script_is_rejected_before_execution(
    tmp_path: Path,
) -> None:
    base, extension = _roots(tmp_path)
    skills = _skills_root(tmp_path)
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01), _materialize_from_request)
    materializer = PinnedExtensionMetadataMaterializer(base, extension, skills, runner)
    script = (
        skills
        / ".claude"
        / "skills"
        / "cfe-borrow"
        / "scripts"
        / "cfe-borrow.ps1"
    )
    script.write_text("# changed after attestation\n", encoding="utf-8")

    result = await materializer.ensure_adopted(_TARGET)

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert (
        result.failure.kind
        is ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION
    )
    assert runner.calls == []


@pytest.mark.asyncio
async def test_invalid_target_never_invokes_borrow(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01), _materialize_from_request)
    materializer = PinnedExtensionMetadataMaterializer(
        base,
        extension,
        _skills_root(tmp_path),
        runner,
    )

    result = await materializer.ensure_adopted(
        ConfigurationTarget("Catalog", "GoldenItem", ("TabularSection", "Lines"))
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is ExtensionMetadataMaterializationFailureKind.INVALID_REQUEST
    assert result.failure.retryability is Retryability.NEVER
    assert runner.calls == []
