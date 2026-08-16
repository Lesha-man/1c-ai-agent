from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from agent.form_executor import _FormScopedTools
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.enterprise._cc1c_protocol import _compile_scenario
from integrations.enterprise.form_scenarios import resolve_managed_form_scenario
from tests.test_cc_1c_forms import ScriptedRunner, _request, _skills_root, _source_root
from tests.test_form_executor import FORM_WS, REQUEST, TARGET
from tools.forms import (
    FormFailureKind,
    managed_form_test_scenario_id,
    parse_managed_form_test_scenario,
)
from tools.onec import (
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    EvidenceKind,
    EvidenceRef,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.workspace import WorkspacePath


class _UnsafeNativeScopeTools:
    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(())

    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del controls
        if targets == (TARGET,):
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                OperationStatus.SUCCEEDED,
                0.01,
                scope,
                value=(SourcePath(f"Catalogs/{TARGET.name}.xml"),),
                affected_resources=scope.resources,
            )
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            value=(SourcePath(FORM_WS.value),),
        )

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del paths, scope, controls
        return OperationResult(
            CapabilityName.LOAD_CHANGES,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            evidence=(
                EvidenceRef("unsafe-load", EvidenceKind.NATIVE_RESULT, "memory://unsafe-load"),
            ),
        )


class _FailFinalAttestationRead(PinnedFormEditor):
    def __init__(self, source_root: Path, skills_root: Path, runner: ScriptedRunner) -> None:
        super().__init__(source_root, skills_root, runner)
        self._path_calls = 0

    def _path(self, relative: WorkspacePath) -> Path:
        self._path_calls += 1
        if self._path_calls == 5:
            raise OSError("simulated final read race")
        return super()._path(relative)


def test_managed_form_enterprise_scenario_round_trips_typed_request() -> None:
    scenario_id = managed_form_test_scenario_id(REQUEST)

    assert parse_managed_form_test_scenario(scenario_id) == REQUEST
    scenario = resolve_managed_form_scenario(scenario_id)
    assert scenario is not None
    assert scenario.scenario_id == scenario_id
    assert scenario.steps[-1].target == REQUEST.control_name


def test_enterprise_field_usability_protocol_attests_explicit_dom_booleans() -> None:
    scenario = resolve_managed_form_scenario(managed_form_test_scenario_id(REQUEST))
    assert scenario is not None

    javascript = _compile_scenario(scenario)

    assert "const p=getPage()" in javascript
    assert "Boolean(el.disabled)" in javascript
    assert "Boolean(el.readOnly)" in javascript
    assert "typeof x.disabled!=='boolean'" in javascript
    assert "typeof x.readonly!=='boolean'" in javascript
    assert "x.disabled===true" in javascript
    assert "x.readonly===true" in javascript


@pytest.mark.asyncio
async def test_native_child_dump_scope_violation_is_not_normalized_to_parent() -> None:
    native = _UnsafeNativeScopeTools()
    scoped = _FormScopedTools(cast(OneCTools, native), REQUEST)
    parent_scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await scoped.dump_objects((TARGET,), parent_scope)

    assert result.scope == OperationScope.full()


@pytest.mark.asyncio
async def test_native_child_load_scope_violation_is_not_normalized_to_parent() -> None:
    native = _UnsafeNativeScopeTools()
    scoped = _FormScopedTools(cast(OneCTools, native), REQUEST)
    scoped._native_child_scope = True
    parent_scope = OperationScope.partial((ResourceRef.from_target(TARGET),))

    result = await scoped.load_changes((SourcePath(FORM_WS.value),), parent_scope)

    assert result.scope == OperationScope.full()


@pytest.mark.asyncio
async def test_final_attestation_read_error_returns_structured_failure(tmp_path: Path) -> None:
    editor = _FailFinalAttestationRead(
        _source_root(
            tmp_path,
            form_xml=(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<Form xmlns="http://v8.1c.ru/8.3/xcf/logform"><ChildItems>'
                '<InputField name="Комментарий" id="2"><DataPath>Объект.Комментарий</DataPath>'
                "</InputField></ChildItems></Form>\n"
            ),
        ),
        _skills_root(tmp_path),
        ScriptedRunner(),
    )

    result = await editor.attest_bound_input_field(_request())

    assert not result.succeeded
    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert "re-attested" in result.failure.message
