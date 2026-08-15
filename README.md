# 1C AI Agent

Autonomous AI development agent for 1C:Enterprise.

## MVP goal

Turn a natural-language 1C development task into a verified change in a TEST infobase:

1. inspect relevant configuration objects and BSL;
2. plan the smallest correct change;
3. edit BSL/XML through stable internal tools;
4. load only the required changes;
5. run Designer/configuration checks;
6. run an acceptance scenario in 1C:Enterprise where required;
7. analyze failures, fix, and retry;
8. return a final diff and verification report.

## Important: two kinds of agents

**Coding agents** work on this GitHub repository through Issues/PRs.

**The product agent** is what this repository is building. It will later perform autonomous 1C development tasks for end users.

The disposable 1C infobases used by CI are integration-test fixtures for the coding agents, not customer development databases.

## Strategy

The project does not reimplement the 1C toolchain from scratch. The MVP integrates existing tooling such as `cc-1c-skills`, `1C_mcp`, and official 1C platform CLI/Designer capabilities behind a small internal `OneCTools` API.

The proprietary/product value is primarily in orchestration, task state, acceptance criteria, verification, retry/recovery, and later the commercial runtime/UX.

## Development roadmap and coding agents

- [`docs/MVP_BACKLOG.md`](docs/MVP_BACKLOG.md) — Product Alpha dependency graph, execution waves, and release gate.
- [`docs/CODING_AGENT_PROMPT.md`](docs/CODING_AGENT_PROMPT.md) — reusable autonomous coding-agent prompt; normally only `AGENT_ID` changes between agent chats.
- [`docs/AGENT_OPERATIONS.md`](docs/AGENT_OPERATIONS.md) — claim/PR/CI coordination rules for multiple agents.

GitHub Issue bodies remain authoritative for each task's scope, dependencies, parallel-safety rules, acceptance criteria, and validation.

## Architecture

```text
User task
   |
   v
Agent Core
(planner / orchestrator / verifier / retry / state)
   |
   v
Unified 1C Tools API
   |
   +--> cc-1c-skills
   +--> 1C_mcp
   +--> 1C CLI / Designer
   +--> Git/workspace
   |
   v
Disposable 1C TEST infobase
```

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for boundaries and phases.

## Current development environment

Initial real-platform CI is Windows with 1C:Enterprise **8.3.27.1644**.

Current bootstrap path:

```text
C:\Program Files\1cv8\8.3.27.1644\bin
```

This is a CI default only. Other machines can override it with `ONEC_BIN`; product code must not depend on this absolute path.

## Local Product Alpha runner

The durable Product Alpha shell accepts one natural-language task, creates its own disposable TEST infobase, preserves task state/evidence for safe resume, and emits human- or machine-readable final reports. Local secrets stay in environment variables; `runtime.local.json` is intentionally ignored and `runtime.local.example.json` contains only non-secret configuration.

See [`docs/LOCAL_RUNTIME.md`](docs/LOCAL_RUNTIME.md) for the supported command, resume/cancellation semantics, task artifacts and stable exit codes.

## CI

The verified bootstrap currently uses the same Windows self-hosted runner for ordinary Python CI and real 1C checks:

- `.github/workflows/ci.yml` — install, Ruff lint/format, mypy and unit tests; always uploads `python-ci-results` diagnostics;
- `.github/workflows/onec-smoke.yml` — real 1C platform checks on the labelled `onec,integration` runner and uploads `onec-smoke-results`.

The first platform smoke test requires no manually created database. It creates a temporary empty file infobase with 1C, verifies it exists, and removes it.

When Ruff lint/format fails, Python CI also emits a reviewable `ruff-autofix.patch` plus individual lint/format diffs and instructions. Coding agents should inspect CI artifacts before asking for manual logs or retrying deterministic failures.

Local platform smoke command:

```powershell
.\scripts\ci\smoke-onec-platform.ps1
```

The next infrastructure milestone is to add a deterministic source fixture under `fixtures/onec/` and real dump/edit/load/check integration tests over fresh temporary infobases.

See [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md).

## Repository layout

```text
agent/              product-agent planning/orchestration/state/verification
tools/              stable internal 1C capability interfaces
integrations/       concrete 1C/open-source adapters
fixtures/onec/      deterministic integration configuration sources
scripts/ci/         Windows/1C CI lifecycle helpers
tests/              unit and real-platform integration tests
docs/               architecture and development contracts
```

## MVP non-goals

Until the autonomous technical core is proven, defer:

- SaaS backend and billing;
- GUI and installer;
- production-base automation;
- customer deployment automation;
- advanced privacy/DLP policies;
- multi-user collaboration;
- broad support for every configuration/platform version.

The first milestone is successful when the product agent can autonomously complete several real tasks against disposable/controlled TEST environments, including at least one failure -> fix -> retest cycle.
