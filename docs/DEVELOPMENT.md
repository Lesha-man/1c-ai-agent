# Development

## Supported bootstrap environment

The initial integration machine is Windows with 1C:Enterprise 8.3.27.1644 installed at:

```text
C:\Program Files\1cv8\8.3.27.1644\bin
```

This path is the CI default, not a core-runtime dependency. Set `ONEC_BIN` to override it on another machine.

## Test tiers

### Unit tests

Must not require a real 1C installation:

```powershell
python -m pytest -m "not integration"
```

Use fakes/mocks for 1C adapters.

### Platform smoke test

Runs on a Windows machine with 1C installed:

```powershell
.\scripts\ci\smoke-onec-platform.ps1
```

It resolves the local platform, creates a brand-new temporary file infobase with `1cv8 CREATEINFOBASE`, verifies that it was created, and removes it in `finally`.

### Full 1C integration tests

The target contract is:

```powershell
python -m pytest -m "integration and onec"
```

These tests will be added as the fixture/tool adapters land. They must create or receive a run-specific disposable infobase, never rely on a manually maintained base, and clean up on both PASS and FAIL.

### Pull-request 1C risk profiles

The repository-owned selector in `scripts/ci/onec_smoke_selection.py` may use the bounded
`workflow-policy` profile only when every changed path belongs to the protected realistic
workflow-policy surface and the pull request changes one of those workflow entry points.
Shared runtime, fixture, integration, selection-policy, mixed, renamed-from, and unknown
paths fail closed to the full suite. Pushes to `main`, manual dispatches, and other
non-pull-request events also run the full suite.

Changes to the selector or its workflow run the full suite and then measure the bounded
profile separately on the same exact-head runner. The `onec-smoke-results` artifact records
the selected profile, total integration seconds, the bounded-profile measurement when
requested, and the ten slowest pytest setup/call/teardown phases. These timings are
diagnostic evidence, not flaky pass/fail thresholds. Both profiles retain fresh disposable
TEST creation and owned cleanup; the bounded profile is not a shared mutable infobase.

## GitHub Actions

The verified bootstrap currently uses one Windows self-hosted runner for both workflows, so Python and real 1C jobs may queue behind each other:

- `.github/workflows/ci.yml`: install + Ruff lint/format + mypy + unit tests;
- `.github/workflows/onec-smoke.yml`: real 1C checks on the labelled Windows runner.

Required 1C labels:

```text
self-hosted
Windows
X64
onec
integration
```

Python CI uploads `python-ci-results` on both PASS and FAIL. It contains raw check output, environment/version information, a Markdown/text summary, and JUnit XML. When Ruff linting or formatting fails it also includes reviewable fix artifacts such as `ruff-autofix.patch`, `ruff-lint-fixes.patch`, `ruff-format.patch`, `ruff-autofix-stat.txt`, and `AUTOFIX.md`.

Real 1C smoke uploads `onec-smoke-results`, including platform resolution and native create-infobase diagnostics.

Coding agents should inspect these artifacts before requesting manual logs or blindly retrying deterministic failures.

## Temporary infobases

Do not commit `1Cv8.1CD`, `.dt`, runtime caches, generated dumps, or test-run directories unless a specific fixture design explicitly requires a versioned binary artifact.

Preferred lifecycle:

```text
repository fixture source
        ↓
run-specific temp directory
        ↓
create empty infobase
        ↓
import/load fixture
        ↓
run destructive integration tests
        ↓
collect diagnostics
        ↓
delete temporary infobase
```

## 1C executable discovery

`scripts/ci/resolve-onec.ps1` checks `ONEC_BIN` first and otherwise uses the current bootstrap default `C:\Program Files\1cv8\8.3.27.1644\bin`.

Agent/product code must not duplicate that absolute path. Platform discovery belongs in configuration/integration code.

## Pull request expectations

Every coding PR should state:

- Issue solved;
- architecture/API changes;
- tests added/updated;
- unit-test result;
- whether real 1C integration was required;
- integration check result when required;
- remaining blockers or follow-ups.

Do not merge a change that claims real 1C support based only on mocked tests.
