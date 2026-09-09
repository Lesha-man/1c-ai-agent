from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-preflight.yml"
VALIDATOR = ROOT / "scripts" / "ci" / "validate-private-realistic-preflight.ps1"
PAID_WORKFLOW = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"
ONEC_WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"
DOCS = ROOT / "docs" / "REALISTIC_BENCHMARK.md"


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _validator() -> str:
    return VALIDATOR.read_text(encoding="utf-8")


def test_preflight_is_owner_pr_comment_only_and_exact_head_bound() -> None:
    text = _workflow()
    assert "issue_comment:" in text
    assert "pull_request:" not in text
    assert "workflow_dispatch:" not in text
    assert "context.actor !== context.repo.owner" in text
    assert "context.payload.comment?.user?.login !== context.repo.owner" in text
    authorize_start = text.index("    if: >-")
    authorize_if = text[authorize_start : text.index("    runs-on:", authorize_start)]
    assert "github.actor == github.repository_owner" in authorize_if
    assert "github.event.comment.user.login == github.repository_owner" in authorize_if
    assert "context.payload.issue?.pull_request" in text
    assert "pr.state !== 'open'" in text
    assert "pr.head?.repo?.full_name" in text
    assert "Fork PRs cannot reach the private realistic preflight." in text
    assert text.count("pr.head?.sha !== candidateSha") >= 2
    assert "Reconfirm exact current PR head before private source access" in text
    assert r"/^\/realistic-preflight ([0-9a-f]{40})$/" in text
    assert "trusted_sha" in text
    assert "String(context.sha)" in text
    assert "context.ref !== 'refs/heads/main'" in text
    assert "github.rest.repos.getBranch" in text
    assert "repository.default_branch !== 'main'" in text
    assert "trustedBranch.protected" not in text
    assert "trustedBranch.commit?.sha !== context.sha" in text
    assert "trustedMainCurrent" in text
    assert text.count("repository.default_branch === 'main'") == 2
    assert text.count("context.sha === trustedSha") == 2
    assert "Trusted main or PR head changed; private source access denied." in text


def test_preflight_publishes_discoverable_status_before_fallible_authorization() -> None:
    text = _workflow()
    authorize = text.index("Authorize exact current PR head and publish discoverable run status")
    owner_guard = text.index(
        "context.payload.comment?.user?.login !== context.repo.owner", authorize
    )
    pending_status = text.index("publishStatus('pending'", owner_guard)
    pr_lookup = text.index("github.rest.pulls.get", pending_status)
    main_lookup = text.index("github.rest.repos.get", pr_lookup)
    ci_attestation = text.index("github.rest.actions.listWorkflowRuns", main_lookup)
    windows_job = text.index("  preflight:", ci_attestation)
    private_source = text.index("- name: Prepare sole realistic source from owner CF")
    assert (
        authorize
        < owner_guard
        < pending_status
        < pr_lookup
        < main_lookup
        < ci_attestation
        < windows_job
        < private_source
    )
    assert "actions/runs/${context.runId}" in text
    assert text.count("github.rest.repos.createCommitStatus") == 2
    assert text.count("statuses: write") == 2
    assert "target_url: runUrl" in text
    assert "context: statusContext" in text
    assert text.count("publishStatus('error'") == 2
    assert "phase=authorization; category=benchmark-environment" in text
    assert "phase=report; category=benchmark-environment" in text
    assert "github.rest.issues.createComment" not in text
    assert "issues: write" not in text


def test_preflight_has_no_paid_or_provider_secret_boundary() -> None:
    text = _workflow()
    assert "secrets." not in text
    assert "paid_model_budget_proxy.py" not in text
    assert "run-private-realistic-paid.ps1" not in text
    assert "run-realistic-benchmark.py" not in text
    assert "confirm_paid_live_run" not in text
    assert text.count("\n  OPENAI_API_KEY: ''") == 1
    assert text.count("\n  DEEPSEEK_API_KEY: ''") == 1
    assert text.count("\n  OPENAI_PROXY_URL: ''") == 1
    assert text.count("\n  ONEC_PAID_MODEL_BROKER_URL: ''") == 1
    assert text.count("\n  PAID_PROXY_OPENAI_API_KEY: ''") == 1
    assert text.count("\n  PAID_PROXY_DEEPSEEK_API_KEY: ''") == 1


def test_preflight_jobs_are_local_and_candidate_ci_is_attested() -> None:
    text = _workflow()
    private_start = text.index("  preflight:")
    report_start = text.index("  report:")
    private = text[private_start:report_start]

    assert "ubuntu-latest" not in text
    assert "windows-latest" not in text
    assert text.count("runs-on: [self-hosted, Windows, X64, onec, integration]") == 3
    assert "candidate_prepare:" not in text
    onec = ONEC_WORKFLOW.read_text(encoding="utf-8")
    assert onec.count('- ".github/workflows/realistic-preflight.yml"') == 2
    assert "actions: read" in text
    assert "github.rest.repos.getContent" in text
    assert "path: '.github/workflows/ci.yml'" in text
    assert "candidateCi.sha !== trustedCi.sha" in text
    assert "github.rest.actions.listWorkflowRuns" in text
    assert "workflow_id: 'ci.yml'" in text
    assert "head_sha: candidateSha" in text
    assert "run.head_sha === candidateSha" in text
    assert "run.status === 'completed'" in text
    assert "run.conclusion === 'success'" in text
    assert "Exact-head CI must complete successfully before private preflight." in text
    assert 'python -m pip install -e ".[dev]"' not in text
    assert "needs: authorize" in private
    assert "Checkout exact candidate before private source access" in private
    assert "Candidate checkout created the trusted-policy destination." in private
    assert "Checkout trusted default-branch policy after candidate checkout" in private
    assert "ONEC_BIN: 'C:\\Program Files\\1cv8\\8.3.27.1644\\bin'" in private
    assert "$bootstrap | python -S -" in private
    assert "import integrations.cc_1c_skills.bootstrap as skills_bootstrap" in private
    assert "import integrations.onec_mcp.bootstrap as mcp_bootstrap" in private
    assert '"skills bootstrap": skills_bootstrap' in private
    assert '"MCP bootstrap": mcp_bootstrap' in private
    assert "imported candidate {label}" in private


def test_preflight_mirrors_non_paid_candidate_trusted_runtime_source_order() -> None:
    text = _workflow()
    attestation = text.index("github.rest.actions.listWorkflowRuns")
    private_job = text.index("  preflight:")
    candidate = text.index(
        "- name: Checkout exact candidate before private source access", private_job
    )
    guard = text.index("- name: Require clean trusted-policy destination", candidate)
    trusted = text.index(
        "- name: Checkout trusted default-branch policy after candidate checkout", guard
    )
    runtime = text.index("- name: Prepare trusted run-owned Product Alpha runtime", trusted)
    recheck = text.index(
        "- name: Reconfirm exact current PR head before private source access", runtime
    )
    source = text.index("- name: Prepare sole realistic source from owner CF", recheck)
    validate = text.index("- name: Validate prepared source integrity without paid broker", source)
    assert (
        attestation
        < private_job
        < candidate
        < guard
        < trusted
        < runtime
        < recheck
        < source
        < validate
    )
    assert text.count("ref: ${{ needs.authorize.outputs.candidate_sha }}") == 1
    assert "ref: ${{ needs.authorize.outputs.trusted_sha }}" in text
    assert "PRIVATE_CF_PROFILE: owner-real-cf" in text
    assert r"PRIVATE_CF_PATH: 'C:\1c-ai-sources\1Cv8.cf'" in text
    assert "smoke-private-cf-source.ps1" in text
    assert "-PreservePreparedRun" in text
    assert "validate-private-realistic-preflight.ps1" in text


def test_preflight_matches_paid_non_paid_policy_contract() -> None:
    preflight = _workflow()
    paid = PAID_WORKFLOW.read_text(encoding="utf-8")
    shared_tokens = (
        "Checkout exact candidate before private source access",
        "Require clean trusted-policy destination",
        "Prepare trusted run-owned Product Alpha runtime",
        "Prepare sole realistic source from owner CF",
        'provider = "openai"',
        'model = "gpt-5.6-terra"',
        'reasoning_effort = "high"',
        'source_origin = "owner-real-cf"',
        'change_mode = "direct"',
        "-PreservePreparedRun",
    )
    for token in shared_tokens:
        assert token in preflight
        assert token in paid


def test_paid_workflow_remains_explicitly_authorized_and_bounded() -> None:
    paid = PAID_WORKFLOW.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in paid
    assert "issue_comment:" not in paid
    assert "confirm_paid_live_run:" in paid
    assert 'if ($env:GITHUB_REF -ne "refs/heads/main")' in paid
    assert "$env:CANDIDATE_SHA -notmatch '^[0-9a-f]{40}$'" in paid
    assert '$env:CONFIRM_PAID_RUN -ne "true"' in paid
    assert "Realistic paid run was not explicitly authorized." in paid
    assert "MAX_WORKFLOW_TURNS: '60'" in paid
    assert "MAX_WORKFLOW_INPUT_TOKENS: '4000000'" in paid
    assert "MAX_WORKFLOW_OUTPUT_TOKENS: '800000'" in paid
    assert "MAX_WORKFLOW_INPUT_PER_CALL: '250000'" in paid
    assert "MAX_WORKFLOW_OUTPUT_PER_CALL: '64000'" in paid
    assert "Requested paid budget exceeds the trusted workflow ceiling." in paid


def test_preflight_cleanup_is_run_owned_and_fail_closed() -> None:
    text = _workflow()
    validator = _validator()
    assert "PRIVATE_REALISTIC_RUNTIME_ROOT" in text
    assert "PRIVATE_CF_PREP_ROOT" in text
    assert (
        text.count("[string]::Equals($parent, $temp, [StringComparison]::OrdinalIgnoreCase)") == 2
    )
    assert "^private-realistic-preflight-runtime-[0-9]+-[0-9]+$" in text
    assert "^private-realistic-preflight-prep-[0-9]+-[0-9]+$" in text
    assert "IO.FileAttributes]::ReparsePoint" in text
    assert "if: always() && env.PRIVATE_REALISTIC_RUNTIME_ROOT != ''" in text
    assert "if: always() && env.PRIVATE_CF_PREP_ROOT != ''" in text
    assert "if: always() && env.PRIVATE_CF_PREP_MANIFEST != ''" in text
    assert "Remove-OwnedPreparedRun $runRoot $runnerTemp" in validator
    assert "Private CF prepared run ownership marker is invalid" in validator
    assert "Assert-ContainedPath" in validator
    assert "Get-TreeFingerprint" in validator
    assert "Resolve-PreparedRunPath" in validator
    assert "must be a direct child of RUNNER_TEMP" in validator
    assert "^private-cf-[0-9a-f]{32}$" in validator
    assert validator.count("Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256") == 2
    assert validator.count('Assert-RealFile $ExpectedCfPath "owner CF"') == 2


def test_preflight_has_independent_idempotent_prepared_run_cleanup_barrier() -> None:
    workflow = _workflow()
    validator = _validator()
    validate = workflow.index("- name: Validate prepared source integrity without paid broker")
    cleanup = workflow.index("- name: Ensure prepared private CF run cleanup")
    runtime_cleanup = workflow.index("- name: Remove run-owned Product Alpha runtime")
    prep_cleanup = workflow.index("- name: Remove local preparation diagnostics")
    assert validate < cleanup < runtime_cleanup < prep_cleanup
    cleanup_step = workflow[cleanup:runtime_cleanup]
    assert "id: prepared_cleanup" in cleanup_step
    assert "if: always() && env.PRIVATE_CF_PREP_MANIFEST != ''" in cleanup_step
    assert "validate-private-realistic-preflight.ps1" in cleanup_step
    assert "-PreparedManifest $env:PRIVATE_CF_PREP_MANIFEST" in cleanup_step
    assert "-CleanupOnly" in cleanup_step
    assert "PREPARED_CLEANUP: ${{ steps.prepared_cleanup.outcome }}" in workflow
    assert '@("prepared-run-cleanup", $env:PREPARED_CLEANUP)' in workflow
    assert "'prepared-run-cleanup'" in workflow

    classifier = workflow[
        workflow.index("# Cleanup failures take precedence") : workflow.index("  report:")
    ]
    assert classifier.index("prepared-run-cleanup") < classifier.index("prepared-source-integrity")

    cleanup_only = validator.index("if ($CleanupOnly) {")
    lifecycle = validator.index("try {", cleanup_only)
    product = validator.index("if ($ProductCommit -notmatch", lifecycle)
    assert cleanup_only < lifecycle < product
    cleanup_function = validator[validator.index("function Remove-OwnedPreparedRun") : cleanup_only]
    assert "if (-not (Test-Path -LiteralPath $run))" in cleanup_function
    assert "Assert-OwnedPreparedRunPresent $run $RunnerTemp" in cleanup_function


def test_validator_binds_cleanup_root_before_fallible_candidate_checks() -> None:
    text = _validator()
    run_root = text.index(
        "$runRoot = Resolve-PreparedRunPath ([string]$prepared.run_root) $runnerTemp"
    )
    cleanup_only = text.index("if ($CleanupOnly) {", run_root)
    lifecycle = text.index("try {", cleanup_only)
    owned = text.index("Assert-OwnedPreparedRunPresent $runRoot $runnerTemp", lifecycle)
    product = text.index("if ($ProductCommit -notmatch", lifecycle)
    candidate = text.index(
        '$candidate = Assert-RealDirectory $CandidateRoot "candidate checkout"', lifecycle
    )
    runtime = text.index(
        "$runtime = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json", lifecycle
    )
    cleanup = text.index("Remove-OwnedPreparedRun $runRoot $runnerTemp", lifecycle)
    assert run_root < cleanup_only < lifecycle < owned < product < candidate < runtime < cleanup
    assert text.index("if ($null -ne $cleanupFailure)") < text.index("if ($null -ne $failure)")


def test_preflight_validates_materialized_infobase_source_and_runtime_contract() -> None:
    text = _validator()
    assert '$ExpectedProfile = "owner-real-cf"' in text
    assert r"$ExpectedCfPath = [IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')" in text
    assert "[int]$prepared.schema_version -ne 1" in text
    assert "[string]$prepared.profile -ne $ExpectedProfile" in text
    assert '"1Cv8.1CD"' in text
    assert '"Configuration.xml"' in text
    assert '[string]$runtime.provider -ne "openai"' in text
    assert '[string]$runtime.model -ne "gpt-5.6-terra"' in text
    assert '[string]$runtime.reasoning_effort -ne "high"' in text
    assert '[string]$runtime.change_mode -ne "direct"' in text
    assert "Owner CF changed after trusted preparation." in text
    assert "Prepared private source changed during unpaid validation." in text


def test_preflight_commit_status_feedback_is_bounded_to_safe_fields() -> None:
    text = _workflow()
    report = text[text.index("  report:") :]
    assert "PREFLIGHT_STATUS" in report
    assert "PREFLIGHT_PHASE" in report
    assert "PREFLIGHT_CATEGORY" in report
    assert "CANDIDATE_PREP_RESULT" not in report
    assert "allowedPhases" in report
    assert "allowedCategories" in report
    assert "finalHeadCurrent" in report
    assert "github.rest.pulls.get" in report
    assert "pr.head?.sha === candidateSha" in report
    assert "phase = 'trusted-main'" in report
    assert "trustedMainCurrent" in report
    assert "TRUSTED_SHA" in report
    assert "trustedBranch.commit?.sha === trustedSha" in report
    assert "repository.default_branch === 'main'" in report
    assert "context.sha === trustedSha" in report
    assert "github.rest.repos.getBranch" in report
    assert "phase = 'head-recheck'" in report
    assert "candidate-dependencies" not in report
    assert "const state = status === 'success' ? 'success' : 'failure'" in report
    assert "const description = `phase=${phase}; category=${category}`" in report
    assert "github.rest.repos.createCommitStatus" in report
    assert "sha: candidateSha" in report
    assert "target_url: runUrl" in report
    assert "context: 'realistic-preflight/local'" in report
    assert "github.rest.issues.createComment" not in report
    assert "cf_sha256" not in report
    assert "PRIVATE_CF_PATH" not in report
    assert "source_root" not in report
    assert "object" not in report.casefold()


def test_unpaid_preflight_documentation_stays_in_allowed_scope() -> None:
    text = " ".join(DOCS.read_text(encoding="utf-8").split()).casefold()
    assert "/realistic-preflight <lowercase-full-40-hex-pr-head>" in text
    assert "current default-branch `main`" in text
    assert "native branch protection is not required" in text
    assert "successful exact-head ci" in text
    assert "local labelled self-hosted windows runner" in text
    assert "no provider secrets" in text
    assert "candidate commit exposes the run url" in text
    assert "same `realistic-preflight/local` status with only pass/fail" in text
