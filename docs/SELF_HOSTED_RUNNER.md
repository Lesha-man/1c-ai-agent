# Windows self-hosted 1C runner

## Purpose

This repository currently uses one Windows self-hosted GitHub Actions runner for both ordinary Python CI and tests that must execute a real local 1C:Enterprise installation.

This is the bootstrap topology that has been verified end to end. Python CI can be moved back to GitHub-hosted runners later if that path is reliable and worth the extra parallel capacity.

## Current bootstrap machine contract

Required 1C runner labels:

```text
self-hosted
Windows
X64
onec
integration
```

Installed platform:

```text
1C:Enterprise 8.3.27.1644
```

Default bin directory:

```text
C:\Program Files\1cv8\8.3.27.1644\bin
```

The workflow passes this as `ONEC_BIN`. A different Windows machine can override the variable instead of changing product code.

## Runner mode

Interactive `run.cmd` is acceptable during the MVP while real 1C/Enterprise test requirements are still being discovered. If the final integration suite is fully non-interactive, the runner can later be converted to a Windows service.

## Python CI diagnostics

`.github/workflows/ci.yml` runs Python checks on the Windows self-hosted runner and always uploads the `python-ci-results` artifact.

The artifact contains raw check output plus useful structured diagnostics such as:

```text
summary.txt
summary.md
environment.txt
ruff.txt
format.txt
mypy.txt
pytest.txt
pytest-junit.xml
```

When Ruff linting or formatting fails, CI also emits:

```text
ruff-lint-fixes.patch
ruff-format.patch
ruff-autofix.patch
ruff-autofix-stat.txt
AUTOFIX.md
```

`ruff-autofix.patch` is generated from safe Ruff fixes followed by Ruff formatting. The patch generator does not require Git to be installed on the runner and restores the checkout after capturing the diff.

## Current 1C smoke workflow

`.github/workflows/onec-smoke.yml` targets the labelled 1C runner and executes:

```powershell
.\scripts\ci\resolve-onec.ps1
.\scripts\ci\smoke-onec-platform.ps1
```

The smoke test creates a brand-new temporary file infobase with the installed platform and removes it after verification. The workflow uploads `onec-smoke-results` even when the smoke test fails.

## Concurrency

There is currently one runner process, so Python and real 1C jobs share runner capacity and execute one job at a time on that machine.

Real 1C jobs use two concurrency layers. The workflow-level group is scoped to the PR/ref and
cancels only stale runs from that same PR. The actual Luna/1C jobs additionally acquire the
repository-wide `onec-integration-${{ github.repository }}` group with
`cancel-in-progress: false`, shared with runner maintenance. This keeps destructive integration
work serialized without allowing a newer commit in an unrelated PR to cancel an active 1C run.

A queued CI job does not prevent coding agents from working on independent ready Issues, but agents should expect Python and 1C checks to queue behind each other until additional runner capacity is introduced.

## Git availability

Git is not required for the current bootstrap CI diagnostics. `actions/checkout` can fall back to archive download, and the Ruff autofix patch is generated in Python.

Future product features that intentionally depend on a Git-backed workspace should declare and verify that dependency explicitly rather than assuming the CI runner has Git in `PATH`.

## Troubleshooting

### Job stays queued

Check that the runner process is running and that all required labels are present in repository Settings -> Actions -> Runners.

### `1cv8.exe` is not found

Run:

```powershell
.\scripts\ci\resolve-onec.ps1
```

or set:

```powershell
$env:ONEC_BIN = "C:\path\to\1cv8\version\bin"
```

### Temporary base remains after a failed test

The smoke harness cleans up in `finally`. Future fixture/integration helpers must preserve this guarantee. A stale run directory may be removed manually only after confirming that no 1C process is still using it.

## Security scope for MVP

The runner is repository-specific and must be used only for trusted branches/PR workflows. Do not expose production infobases or production credentials to integration jobs.
