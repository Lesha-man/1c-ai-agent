# Architecture

## Product goal

`1c-ai-agent` is an autonomous software-development agent for 1C:Enterprise. A user gives a natural-language development task; the product must inspect the configuration, plan the change, edit it, load the smallest required delta, verify the result in Designer/1C:Enterprise, repair failures, and return a verified diff.

## Critical distinction

There are two different kinds of agents in this project:

1. **Coding agents** develop this repository through GitHub Issues and pull requests.
2. **The product agent** is the runtime we are building. It will later perform 1C development tasks for end users.

The repository's 1C infobases are integration-test fixtures for coding agents. They are not customer bases and are not manually maintained development environments.

## Layers

```text
User task
   |
   v
Agent core
(planner / orchestrator / verifier / retry / task state)
   |
   v
Stable semantic OneCTools capabilities
   |
   v
Explicit backend selection + durable provenance
   |
   +--> cc-1c-skills adapter
   +--> 1C_mcp adapter
   +--> Designer/CLI adapter
   +--> Enterprise test backend(s)
   +--> Git workspace adapter
   |
   v
Temporary TEST infobase
```

### `agent/`
Owns product behavior: planning, state transitions, orchestration, verification, retries, stopping conditions, final reports.

### `tools/`
Owns stable capabilities exposed to the agent core. The core must not know concrete MCP command names, executable paths, or third-party file layouts.

### `integrations/`
Owns concrete adapters for open-source tooling and the 1C platform.

Official development standards use a separate `tools.onec_standards` contract and
`integrations/onec_standards` provider. An explicit bounded sync reads only the approved
`https://its.1c.ru/db/v8std` hierarchy and builds an atomic local SQLite/FTS snapshot.
The snapshot is populated with the operator's authorized official-source access, remains
outside source control and release/CI artifacts, and must not be redistributed. Runtime
search/read operations work offline from that snapshot and expose only bounded evidence
chunks with provenance, completeness and freshness; they never insert the full corpus into
one model request.

### `fixtures/onec/`
Owns deterministic repository-controlled 1C test configuration sources. CI creates a fresh temporary file infobase from these sources and destroys it after the run.

### `scripts/ci/`
Owns Windows/1C bootstrap and integration-test lifecycle scripts.

## Runtime invariants

- A successful file edit or configuration load is never enough to mark a task complete.
- Completion requires explicit verification evidence for every acceptance criterion.
- Expensive 1C verification starts only after the current cumulative candidate and plan revision have an adversarial review PASS; completion then checks the same durable binding without a redundant model review.
- Real 1C tests run only against disposable TEST infobases.
- Every failed attempt keeps diagnostics and the diff needed for the next reasoning step.
- The agent core depends only on internal capability interfaces.
- Backend selection is explicit and fail-closed; selected provider, revision and capability surface are bound to resume identity and final provenance.
- Prefer partial object/module operations over full configuration round-trips when the platform/tooling supports them.
- A destructive integration test must start from a clean fixture and must clean up after itself.

## MVP phases

### Phase A — infrastructure

- deterministic 1C fixture;
- create/import/destroy temporary infobase;
- Windows self-hosted integration CI;
- proven dump/edit/load/check round-trip.

### Phase B — stable tools API

- adapters over `cc-1c-skills`, `1C_mcp`, 1C CLI/Designer;
- normalized errors/results;
- workspace diff and rollback.

### Phase C — autonomous code loop

- task state;
- planner;
- executor;
- verifier;
- failure -> fix -> retest.

### Phase D — real 1C development breadth

- metadata changes;
- managed forms;
- Enterprise acceptance scenarios;
- reproducible benchmark on realistic configuration copies.

## Deferred until the technical core works

GUI, installer, SaaS backend, billing, multi-tenancy, customer deployment automation, production-base operation, and advanced privacy/DLP controls.
