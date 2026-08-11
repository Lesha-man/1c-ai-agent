# Development

## Supported bootstrap environment

The initial integration machine is Windows with 1C:Enterprise 8.3.27.1644 installed at:

```text
C:\Program Files\1cv8\8.3.27.1644\bin
```

This path is the CI default, not a core-runtime dependency. Set `ONEC_BIN` to override it on another machine.

## Test tiers

### Unit tests

Run everywhere and must not require 1C:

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

## GitHub Actions

- `.github/workflows/ci.yml`: Python formatting/lint/type/unit tests on GitHub-hosted runners.
- `.github/workflows/onec-smoke.yml`: real 1C checks on the labelled Windows self-hosted runner.

Required self-hosted labels:

```text
self-hosted
Windows
X64
onec
integration
```

Only the 1C workflow should depend on that machine.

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
