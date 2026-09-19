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

**The product agent** is what this repository is building. In the target commercial composition its
planning/orchestration/model access runs in the SaaS control plane, while privileged 1C execution
runs through an enrolled customer-side worker. The existing local runtime remains a supported
developer/integration harness over the same agent and semantic tool contracts.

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

The commercial target is SaaS-first without moving the 1C platform or local credentials into the
cloud:

```text
User browser
    |
    v
1C AI Developer SaaS
(web/API/auth + agent orchestration + model access)
    |
    | authenticated outbound worker channel
    v
Customer-side 1C Worker
(local semantic OneCTools execution + workspace + disposable TEST)
    |
    v
Explicitly registered DEV/TEST 1C infobase
```

The cloud agent still reasons only in repository-owned semantic capabilities. The worker never
exposes a generic shell, arbitrary filesystem API, raw SQL, or native-command proxy. Local CLI
composition bypasses the network boundary but reuses the same agent/task/tool contracts.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for ownership boundaries,
[`docs/REMOTE_WORKER_PROTOCOL.md`](docs/REMOTE_WORKER_PROTOCOL.md) for the versioned
transport-independent remote semantic protocol, and
[`docs/KNOWLEDGE_CONTEXT.md`](docs/KNOWLEDGE_CONTEXT.md) for bounded model-agnostic 1C
knowledge assembly.

## Current development environment

Initial real-platform CI is Windows with 1C:Enterprise **8.3.27.1644**.

Current bootstrap path:

```text
C:\Program Files\1cv8\8.3.27.1644\bin
```

This is a CI default only. Other machines can override it with `ONEC_BIN`; product code must not depend on this absolute path.

## Local development/Product Alpha runner

The durable local shell accepts one natural-language task, creates its own disposable TEST infobase,
preserves task state/evidence for safe resume, and emits human- or machine-readable final reports.
It remains the supported development/integration harness; it is not the normal commercial end-user
UI. Local secrets stay in environment variables; `runtime.local.json` is intentionally ignored and
`runtime.local.example.json` contains only non-secret configuration.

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

The real-platform suite uses repository-controlled fixtures and fresh run-owned disposable TEST
infobases; it does not depend on a manually maintained customer database.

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

## Commercialization scope

The autonomous technical-core gates have been proven, so SaaS is now the target commercial product
architecture rather than an indefinitely deferred idea. Implementation proceeds from the
SaaS/worker contract into the customer worker, cloud runtime, tenant/security boundary, web UI,
distribution, operations and billing as separate reviewable Issues.

Still out of scope for the current architecture layer are production-base automation, direct DBMS
manipulation, a cloud-hosted copy of the customer's 1C platform, generic remote administration, and
unbounded support for every configuration/platform version. External beta and paid-beta gates remain
separate from the architecture contract; see [`docs/MVP_BACKLOG.md`](docs/MVP_BACKLOG.md).
