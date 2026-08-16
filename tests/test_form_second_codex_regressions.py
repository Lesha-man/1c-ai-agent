from __future__ import annotations

from pathlib import Path
from time import perf_counter
from typing import cast

import pytest

from agent.form_executor import FormExecutor
from agent.state import MutationState, TaskStatus, ToolOutcomeStatus
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.enterprise._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner
from integrations.enterprise.form_scenarios import resolve_managed_form_scenario
from integrations.enterprise.local_backend import (
    LocalCc1cWebTestBackend,
    _bootstrap_complete,
)
from tests.test_cc_1c_forms import (
    ScriptedRunner,
    _request,
    _skills_root,
    _source_root,
)
from tests.test_form_executor import (
    REQUEST,
    FakeFormTools,
    FakePlatformTools,
    FormWorkspace,
    _state_and_plan,
)
from tools.forms import FormFailureKind, FormTools, managed_form_test_scenario_id
from tools.onec import CapabilityName, OneCTools, OperationControls
from tools.workspace import Workspace

_DEFAULT_OBJECT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog>
    <Properties>
      <Name>GoldenItem</Name>
      <DefaultObjectForm>Catalog.GoldenItem.Form.ObjectForm</DefaultObjectForm>
    </Properties>
    <ChildObjects>
      <Attribute><Properties><Name>Комментарий</Name></Properties></Attribute>
    </ChildObjects>
  </Catalog>
</MetaDataObject>
"""


@pytest.mark.asyncio
async def test_enterprise_form_requires_explicit_requested_default_form(tmp_path: Path) -> None:
    object_xml = _DEFAULT_OBJECT_XML.replace(
        "Catalog.GoldenItem.Form.ObjectForm",
        "Catalog.GoldenItem.Form.OtherForm",
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        _source_root(tmp_path, object_xml=object_xml),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.analyze_form(_request())

    assert not result.succeeded
    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.INVALID_REQUEST
    assert "default object form" in result.failure.message
    assert runner.calls == []


def test_enterprise_scenario_declares_default_form_identity_precondition() -> None:
    scenario = resolve_managed_form_scenario(managed_form_test_scenario_id(REQUEST))

    assert scenario is not None
    assert any("default object form" in item for item in scenario.preconditions)


@pytest.mark.asyncio
async def test_binding_lookup_ignores_nested_tabular_section_attributes(tmp_path: Path) -> None:
    object_xml = _DEFAULT_OBJECT_XML.replace(
        "</ChildObjects>",
        """  <TabularSection>
        <Properties><Name>Rows</Name></Properties>
        <ChildObjects>
          <Attribute><Properties><Name>Комментарий</Name></Properties></Attribute>
        </ChildObjects>
      </TabularSection>
    </ChildObjects>""",
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        _source_root(tmp_path, object_xml=object_xml),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.analyze_form(_request())

    assert result.succeeded
    assert [name for name, _ in runner.calls] == ["form-info"]


@pytest.mark.asyncio
async def test_nested_only_binding_does_not_authorize_object_data_path(tmp_path: Path) -> None:
    object_xml = _DEFAULT_OBJECT_XML.replace(
        "      <Attribute><Properties><Name>Комментарий</Name></Properties></Attribute>\n",
        """      <TabularSection>
        <Properties><Name>Rows</Name></Properties>
        <ChildObjects>
          <Attribute><Properties><Name>Комментарий</Name></Properties></Attribute>
        </ChildObjects>
      </TabularSection>
""",
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        _source_root(tmp_path, object_xml=object_xml),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.analyze_form(_request())

    assert not result.succeeded
    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.METADATA_BINDING_MISSING
    assert runner.calls == []


@pytest.mark.asyncio
async def test_form_unknown_mutation_is_persisted_for_reconciliation() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    forms = FakeFormTools(workspace, "unknown")
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-attempt-1",
        now="2026-08-16T05:00:00+00:00",
    )

    assert result.state.status is TaskStatus.BLOCKED
    outcome = result.state.attempts[-1].tool_outcomes[-1]
    assert outcome.operation_id == "form-attempt-1:3:add_bound_input_field"
    assert outcome.capability is CapabilityName.WRITE_TEXT
    assert outcome.status is ToolOutcomeStatus.UNKNOWN
    assert outcome.mutation_state is MutationState.UNKNOWN
    assert outcome.evidence_ids


class _BootstrapRunner:
    def __init__(self, run_root: Path) -> None:
        self.run_root = run_root
        self.calls = 0
        self.saw_clean_state = False

    async def run(
        self,
        executable: Path,
        arguments: tuple[str, ...],
        controls: OperationControls,
        *,
        cwd: Path | None = None,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
    ) -> TreeProcessOutcome:
        del executable, arguments, controls, cwd, stdin, env
        self.calls += 1
        self.saw_clean_state = (
            not (self.run_root / "cc-1c-skills").exists()
            and not (self.run_root / "enterprise-runtime").exists()
        )
        (self.run_root / "cc-1c-skills").mkdir()
        runtime = self.run_root / "enterprise-runtime"
        (runtime / "web-test").mkdir(parents=True)
        (runtime / "web-publish").mkdir()
        (runtime / "node").mkdir()
        (runtime / "node" / "node.exe").write_bytes(b"node")
        (runtime / "playwright-browsers").mkdir()
        (runtime / "apache-seed" / "bin").mkdir(parents=True)
        (runtime / "apache-seed" / "bin" / "httpd.exe").write_bytes(b"apache")
        return TreeProcessOutcome(True, 0, stdout="prepared")


@pytest.mark.asyncio
async def test_partial_enterprise_bootstrap_is_rebuilt_and_marked_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "run"
    infobase = run_root / "infobase"
    infobase.mkdir(parents=True)
    (infobase / "1Cv8.1CD").write_bytes(b"db")
    (run_root / ".onec-ai-disposable-test").write_text(
        "onec-ai-disposable-test-v1\n",
        encoding="utf-8",
    )
    (run_root / "cc-1c-skills").mkdir()
    (run_root / "enterprise-runtime").mkdir()
    (run_root / "node-extract").mkdir()
    (run_root / "node-extract" / "stale.txt").write_text("partial", encoding="utf-8")
    evidence = tmp_path / "evidence"
    python_executable = tmp_path / "python.exe"
    onec_bin = tmp_path / "onec-bin"
    prepare_script = tmp_path / "repo" / "scripts" / "ci" / "prepare.ps1"
    python_executable.write_bytes(b"python")
    onec_bin.mkdir()
    (onec_bin / "1cv8.exe").write_bytes(b"1c")
    (onec_bin / "wsap24.dll").write_bytes(b"web")
    prepare_script.parent.mkdir(parents=True)
    prepare_script.write_text("# test", encoding="utf-8")
    runner = _BootstrapRunner(run_root)
    monkeypatch.setattr(
        "integrations.enterprise.local_backend.shutil.which",
        lambda _name: "powershell.exe",
    )
    backend = LocalCc1cWebTestBackend(
        run_root=run_root,
        infobase_path=infobase,
        evidence_root=evidence,
        python_executable=python_executable,
        onec_bin=onec_bin,
        prepare_script=prepare_script,
        runner=cast(WindowsOwnedTreeRunner, runner),
    )

    first = await backend._ensure_prepared(OperationControls(timeout_seconds=30), perf_counter())
    second = await backend._ensure_prepared(OperationControls(timeout_seconds=30), perf_counter())

    assert first is None and second is None
    assert runner.calls == 1
    assert runner.saw_clean_state
    assert not (run_root / "node-extract").exists()
    assert _bootstrap_complete(run_root)
