from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.run_realistic_luna_canary import (
    CANARY_ATTRIBUTE,
    CANARY_INPUT_ALLOWANCE_PER_CALL,
    CANARY_MAX_INPUT_TOKENS,
    CANARY_MAX_MODEL_TURNS,
    CANARY_MAX_OUTPUT_TOKENS,
    CANARY_MODEL,
    CANARY_OUTPUT_ALLOWANCE_PER_CALL,
    CANARY_REASONING_EFFORT,
    CANARY_STRING_LENGTH,
    CANARY_TASK_SECONDS,
    _attest_product_commit,
    _goal,
    _provider_gateways,
    _provider_result_is_confirmed,
    _safe_exception_class_chain,
    _safe_last_mcp_diagnostic_code,
    _safe_proxy_scheme,
    _select_catalog,
    _wrap_async_method,
    _wrap_provider_model,
    _wrap_provider_transport,
)
from tests.golden import _planner_reason_class
from tests.realistic.private_tasks import prepare_source

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"
SMOKE_WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"


def test_luna_canary_is_one_small_real_metadata_task(tmp_path: Path) -> None:
    skipped = tmp_path / "Catalogs" / "Already.xml"
    target = tmp_path / "Catalogs" / "Target.xml"
    skipped.parent.mkdir()
    skipped.write_text(f"<Name>{CANARY_ATTRIBUTE}</Name>", encoding="utf-8")
    target.write_text("<Catalog><Name>Target</Name></Catalog>", encoding="utf-8")
    source = SimpleNamespace(
        metadata=(
            SimpleNamespace(relative="Catalogs/Already.xml", path=skipped),
            SimpleNamespace(relative="Catalogs/Target.xml", path=target),
        )
    )

    name, path = _select_catalog(source)
    goal = _goal(name)

    assert CANARY_MODEL == "gpt-5.6-luna"
    assert CANARY_REASONING_EFFORT == "low"
    assert CANARY_MAX_MODEL_TURNS == 4
    assert CANARY_TASK_SECONDS == 900.0
    assert CANARY_MAX_INPUT_TOKENS >= (CANARY_MAX_MODEL_TURNS * CANARY_INPUT_ALLOWANCE_PER_CALL)
    assert CANARY_MAX_OUTPUT_TOKENS >= (CANARY_MAX_MODEL_TURNS * CANARY_OUTPUT_ALLOWANCE_PER_CALL)
    assert CANARY_STRING_LENGTH == 20
    assert (name, path) == ("Target", "Catalogs/Target.xml")
    assert "справочник `Target`" in goal
    assert f"`{CANARY_ATTRIBUTE}`" in goal
    assert "Строка(20)" in goal
    assert "Других изменений не вносите" in goal


def test_luna_canary_indexes_a_real_hierarchical_catalog_shape(tmp_path: Path) -> None:
    (tmp_path / "Configuration.xml").write_text("<Configuration />", encoding="utf-8")
    catalog = tmp_path / "Catalogs" / "Target.xml"
    catalog.parent.mkdir()
    catalog.write_text("<Catalog><Name>Target</Name></Catalog>", encoding="utf-8")

    source = prepare_source(tmp_path)

    assert _select_catalog(source) == ("Target", "Catalogs/Target.xml")


def test_luna_canary_attests_detached_head_without_git_executable(tmp_path: Path) -> None:
    commit = "a" * 40
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text(commit + "\n", encoding="ascii")

    assert _attest_product_commit(commit, repository_root=tmp_path) == commit


def test_luna_canary_planner_reason_classifier_is_value_free() -> None:
    secret = "SENSITIVE-MODEL-VALUE"
    reason = (
        "planner semantic validation failed: mutating resource "
        f"{secret!r} is not linked to its cited discovery evidence"
    )

    classification = _planner_reason_class(reason)

    assert classification == "semantic-provenance"
    assert secret not in classification
    assert (
        _planner_reason_class(
            "planner semantic validation failed: metadata/form plan cannot be source-edit-only"
        )
        == "semantic-scope"
    )
    assert (
        _planner_reason_class(
            "planner semantic validation failed: typed metadata request requires one exact "
            "partial-load implementation step"
        )
        == "semantic-metadata-request"
    )


@pytest.mark.asyncio
async def test_luna_canary_phase_wrapper_observes_without_stopping_execution() -> None:
    class Model:
        calls: int = 0

        async def invoke(self) -> object:
            self.calls += 1
            return object()

    model = Model()
    _wrap_async_method(model, "invoke", "planner-model-invoke")

    result = await model.invoke()

    assert result is not None
    assert model.calls == 1


def test_luna_canary_requires_provider_request_id_and_positive_usage() -> None:
    confirmed = SimpleNamespace(
        failure=None,
        provider_request_id="req-confirmed",
        usage=SimpleNamespace(input_tokens=10, output_tokens=2, total_tokens=12),
    )
    assert _provider_result_is_confirmed(confirmed)

    assert not _provider_result_is_confirmed(
        SimpleNamespace(
            failure=SimpleNamespace(kind=SimpleNamespace(value="authentication")),
            provider_request_id=None,
            usage=None,
        )
    )
    assert not _provider_result_is_confirmed(
        SimpleNamespace(
            failure=None,
            provider_request_id=None,
            usage=SimpleNamespace(input_tokens=10, output_tokens=2, total_tokens=12),
        )
    )
    assert not _provider_result_is_confirmed(
        SimpleNamespace(
            failure=None,
            provider_request_id="req-no-usage",
            usage=SimpleNamespace(input_tokens=10, output_tokens=0, total_tokens=10),
        )
    )


def test_luna_canary_mcp_diagnostic_code_is_value_free() -> None:
    secret = "private-path-and-message"
    state = SimpleNamespace(
        attempts=(
            SimpleNamespace(
                tool_outcomes=(
                    SimpleNamespace(
                        diagnostic=(
                            "MCP mutation outcome is unknown; reconcile before any retry | "
                            f"mcp.protocol: {secret}"
                        )
                    ),
                )
            ),
        )
    )

    code = _safe_last_mcp_diagnostic_code(state)

    assert code == "mcp.protocol"
    assert secret not in code
    assert _safe_last_mcp_diagnostic_code(SimpleNamespace(attempts=())) == "none"


def test_luna_canary_proxy_diagnostics_are_value_free() -> None:
    assert _safe_proxy_scheme(None) == "none"
    assert _safe_proxy_scheme("http://user:secret@proxy.example:8080") == "http"
    assert _safe_proxy_scheme("https://user:secret@proxy.example:8443") == "https"
    assert _safe_proxy_scheme("socks5://user:secret@proxy.example:1080") == "invalid"

    inner = ConnectionError("proxy.example user:secret")
    outer = RuntimeError("another secret")
    outer.__cause__ = inner
    signature = _safe_exception_class_chain(outer)
    assert signature == "RuntimeError>ConnectionError"
    assert "secret" not in signature
    assert "proxy.example" not in signature


@pytest.mark.asyncio
async def test_luna_canary_transport_diagnostic_logs_only_safe_shape(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Responses:
        async def create(self, **kwargs: object) -> object:
            del kwargs
            raise ConnectionError("http://user:secret@private-proxy.example")

    responses = Responses()
    runtime_model = SimpleNamespace(_client=SimpleNamespace(responses=responses))

    class Pool:
        def runtime_model(self, stage: object) -> object:
            assert stage == "planner"
            return runtime_model

    gateway = SimpleNamespace(_pool=Pool(), stage="planner")
    _wrap_provider_transport(gateway)

    with pytest.raises(ConnectionError):
        await responses.create(model="test")

    output = capsys.readouterr().out
    assert "class_chain=ConnectionError" in output
    assert "status=none" in output
    assert "request_id_present=false" in output
    assert "secret" not in output
    assert "private-proxy.example" not in output


@pytest.mark.asyncio
async def test_luna_canary_counts_only_provider_confirmed_results() -> None:
    results = iter(
        (
            SimpleNamespace(
                failure=None,
                provider_request_id="req-confirmed",
                usage=SimpleNamespace(input_tokens=5, output_tokens=1, total_tokens=6),
            ),
            SimpleNamespace(
                failure=SimpleNamespace(kind=SimpleNamespace(value="authentication")),
                provider_request_id=None,
                usage=None,
            ),
        )
    )

    class Model:
        async def invoke(self) -> object:
            return next(results)

    counters: dict[str, int] = {}
    model = Model()
    _wrap_provider_model(model, counters)

    await model.invoke()
    await model.invoke()

    assert counters == {"calls": 2, "confirmed": 1}


def test_luna_canary_observes_all_stage_gateways() -> None:
    planning = object()
    final_review = object()

    class Pool:
        def stage_gateways(self) -> tuple[object, object]:
            return planning, final_review

    session = SimpleNamespace(models=Pool(), model=object())

    assert _provider_gateways(session) == (planning, final_review)
    assert _provider_gateways(SimpleNamespace(models=None, model=planning)) == (planning,)


def test_luna_canary_runs_before_pr68_smoke_and_requires_full_cow_task() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    smoke = SMOKE_WORKFLOW.read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "run_realistic_luna_canary.py").read_text(encoding="utf-8")

    assert "workflow_call:" in text
    assert "product_sha:" in text
    assert "ref: ${{ inputs.product_sha }}" in text
    assert "OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" not in {
        line.strip() for line in text.splitlines()
    }
    assert "PAID_PROXY_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in text
    assert "OPENAI_PROXY_URL: ${{ secrets.OPENAI_PROXY_URL }}" in text
    assert "PAID_PROXY_OPENAI_MODEL: gpt-5.6-luna" in text
    assert "PAID_PROXY_OPENAI_REASONING_EFFORT: low" in text
    assert "ref: ${{ github.event.pull_request.base.sha }}" in text
    assert "path: .trusted-policy" in text
    assert ".trusted-policy\\scripts\\ci\\paid_model_budget_proxy.py" in text
    assert "$env:OPENAI_API_KEY = $brokerToken" in text
    assert "$env:OPENAI_PROXY_URL = $null" in text
    assert "$env:ONEC_PAID_MODEL_BROKER_URL = $brokerUrl" in text
    assert '$env:NO_PROXY = "127.0.0.1,localhost"' in text
    assert "gpt-5.6-luna" in text
    assert 'reasoning_effort = "low"' in text
    assert "max_attempts = 1" in text
    assert "max_cycles = 1" in text
    assert "run_realistic_luna_canary.py" in text
    assert "smoke-private-cf-source.ps1" in text
    assert "-PreservePreparedRun" in text
    assert "Run focused static and unit checks before model use" in text
    assert "test_discovery_exact_metadata_anchor.py" in text
    assert "test_onec_mcp_fast_initial_index.py" in text
    assert "Probe OpenAI proxy without provider credential" in text
    assert '"GET",' in text
    assert '"https://api.openai.com/v1/models"' in text
    assert "if status != 401:" in text
    preflight = text.split("- name: Probe OpenAI proxy without provider credential", 1)[1].split(
        "- name: Prepare cached owner CF and candidate runtime", 1
    )[0]
    assert "OPENAI_API_KEY" not in preflight
    assert "PAID_PROXY_OPENAI_API_KEY" not in preflight
    assert "Authorization" not in preflight
    assert "str(exc)" not in preflight
    assert "repr(exc)" not in preflight
    assert text.index("Probe OpenAI proxy without provider credential") < text.index(
        "Prepare cached owner CF and candidate runtime"
    )
    assert "Measure production COW baseline before model use" in text
    assert ".git\\HEAD" in text
    assert "git rev-parse HEAD" not in text
    assert '$env:PAID_PROXY_MAX_MODEL_TURNS = "4"' in text
    assert '$env:PAID_PROXY_MAX_INPUT_TOKENS = "1000000"' in text
    assert '$env:PAID_PROXY_MAX_OUTPUT_TOKENS = "64000"' in text
    assert '$env:PAID_PROXY_MAX_LIFETIME_SECONDS = "900"' in text

    assert "_ModelDispatchReached" not in script
    assert "_materialize_dispatch_workspace" not in script
    assert "workspace_root=source.root" in script
    assert "TaskStatus.COMPLETED" in script
    assert "provider_request_id" in script
    assert "Luna provider transport error" in script
    assert "last_mcp_diagnostic" in script
    assert "proxy_scheme" in script
    assert "store=True" in script
    assert "_enable_canary_response_storage(session)" in script
    assert "1 <= calls <= CANARY_MAX_MODEL_TURNS" in script
    assert "provider_confirmed == calls" in script
    assert "ledger.prevented_calls == 0" in script
    for capability in (
        "dumps >= 1",
        "loads >= 1",
        "checks >= 1",
        "updates >= 1",
    ):
        assert capability in script

    assert "github.event.pull_request.number == 68" in smoke
    assert "uses: ./.github/workflows/realistic-luna-canary.yml" in smoke
    assert "product_sha: ${{ github.event.pull_request.head.sha }}" in smoke
    assert "needs: realistic-luna-canary" in smoke
    assert "needs.realistic-luna-canary.result == 'success'" in smoke
