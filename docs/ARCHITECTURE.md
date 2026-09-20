# Architecture

## Product goal

`1c-ai-agent` is an autonomous software-development agent for 1C:Enterprise. A user gives a
natural-language development task; the product must inspect the configuration, plan the change,
edit it, load the smallest required delta, verify the result in Designer/1C:Enterprise, repair
failures, and return a verified diff.

The target commercial composition is SaaS-first: the browser, durable cloud task state, autonomous
agent orchestration and model-provider access run in the SaaS control plane, while every privileged
1C/platform operation remains beside the customer's explicitly registered DEV/TEST environment in
a constrained customer-side worker. The local runtime remains a developer/integration composition
of the same contracts, not a second commercial architecture.

## Critical distinction

There are two different kinds of agents in this project:

1. **Coding agents** develop this repository through GitHub Issues and pull requests.
2. **The product agent** is the runtime we are building. It will later perform 1C development tasks for end users.

The repository's 1C infobases are integration-test fixtures for coding agents. They are not customer bases and are not manually maintained development environments.

## Commercial composition

```text
User browser
    |
    v
SaaS control plane
(web/API/auth/task state + planner/orchestrator/verifier + model gateway)
    |
    | versioned remote semantic capability protocol
    | outbound worker connection; no inbound customer port required
    v
Customer-side 1C Worker
(local capability policy + OneCTools adapters + workspace/disposable TEST lifecycle)
    |
    +--> cc-1c-skills / 1C_mcp where admitted
    +--> official 1C CLI / Designer
    +--> Enterprise/TestClient backends
    |
    v
Explicitly registered DEV/TEST 1C infobase
```

The SaaS control plane never receives local 1C credentials or a generic local execution primitive.
The worker receives semantic requests only. Native commands, executable paths, connection material
and process/filesystem containment remain local integration concerns.

The transport-independent contract is [`REMOTE_WORKER_PROTOCOL.md`](REMOTE_WORKER_PROTOCOL.md).
It serializes existing semantic capability intent/result/evidence and fail-closed mutation state; it
does not make WebSocket, SSE, gRPC or another transport part of agent semantics.

## Local development composition

The existing local CLI/runtime remains supported for development, deterministic tests and local
integration. It wires the agent core directly to local semantic tools and therefore does not need
the remote envelope, but it must preserve the same task, capability, verification, retry and Apply
invariants. Commercial behavior must not fork into a separate "SaaS agent" implementation.

## Repository layers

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

The common model-agnostic knowledge policy is documented in
[`KNOWLEDGE_CONTEXT.md`](KNOWLEDGE_CONTEXT.md). It composes project evidence,
exact-version platform documentation, official `v8std`, project-local authoring references and
compact work-unit summaries under the existing hard model-request budget. Knowledge evidence never
expands mutation authority and is selected without provider/model-name rules.

### `fixtures/onec/`
Owns deterministic repository-controlled 1C test configuration sources. CI creates a fresh temporary file infobase from these sources and destroys it after the run.

### `scripts/ci/`
Owns Windows/1C bootstrap and integration-test lifecycle scripts.

## Runtime invariants

- Cloud orchestration/model access and local privileged 1C execution are separate authorities; neither side may silently assume the other's state.
- The worker accepts only versioned repository-owned semantic operations for an enrolled tenant/base; no generic shell/filesystem/SQL/native-command escape hatch is part of the product protocol.
- 1C/database credentials, worker credentials, local API keys and unrestricted local paths remain on the worker and never enter model prompts or cloud task artifacts.
- Customer source/evidence sent to SaaS is customer data: transfer is task-needed, bounded, tenant-scoped and retention/deletion governed.
- A disconnected/ambiguous mutating operation is never blindly replayed; `UNKNOWN` requires reconciliation before retry.
- SaaS Apply approval binds the exact verified candidate, destination and expected baseline, while the worker still performs the local #98 drift check immediately before mutation.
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

### Phase E — SaaS commercial runtime

The technical-core/product-alpha gates are complete. Commercialization now follows the contract
frozen by #218:

1. #218 defines cloud/worker authority, data handling and the remote semantic protocol.
2. #205, #219 and #220 implement the worker, cloud runtime and tenant/security boundary in parallel
   once that contract is merged.
3. #221 adds the browser UI over the cloud API; it never talks directly to the worker.
4. #222 packages the worker; #225 operates the hosted control plane; #223 adds commercial
   metering/subscriptions.
5. #224 proves the first browser -> cloud agent -> customer worker -> real 1C SaaS flow.

Production-base deployment, direct DBMS manipulation, a cloud-hosted customer 1C platform and
generic remote administration remain explicit non-goals unless a later dedicated Issue changes
that boundary.
