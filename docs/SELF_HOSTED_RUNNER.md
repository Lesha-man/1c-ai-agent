# Windows self-hosted 1C runner

## Purpose

This repository uses a Windows self-hosted GitHub Actions runner for tests that must execute a real local 1C:Enterprise installation.

Ordinary Python checks stay on GitHub-hosted runners.

## Current bootstrap machine contract

Required runner labels:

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

## Current smoke workflow

`.github/workflows/onec-smoke.yml` targets only this runner and executes:

```powershell
.\scripts\ci\resolve-onec.ps1
.\scripts\ci\smoke-onec-platform.ps1
```

The smoke test creates a brand-new temporary file infobase with the installed platform and removes it after verification.

## Concurrency

Real 1C jobs use a repository-level `concurrency` group with `cancel-in-progress: false` so two PRs cannot run destructive 1C integration work at the same time on this machine.

Parallel coding agents may still work and run ordinary unit CI concurrently; their real 1C jobs queue.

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
