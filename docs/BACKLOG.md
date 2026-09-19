# Backlog design

This document is the contract for generating GitHub Issues for coding agents.

## Current backlog status

The Product Alpha technical-core and realistic-configuration gates are complete. GitHub Issue bodies
remain authoritative for current work; this document now describes queue policy plus the post-Alpha
commercialization direction.

The next product architecture boundary is #218. Once its SaaS/control-plane ↔ customer-worker
contract is merged, #205 (worker), #219 (cloud runtime) and #220 (tenant/security) may progress in
parallel where their touched paths and contracts remain independent.

## Issue shape

Every implementation Issue should include:

- **Goal** — one observable capability or infrastructure outcome.
- **Why now** — the architectural reason this belongs at the current phase.
- **Depends on** — explicit hard dependencies by Issue number once generated.
- **Scope** — what must be implemented.
- **Acceptance criteria** — objective completion conditions.
- **Tests** — unit and/or real 1C integration evidence required.
- **Non-goals** — adjacent work explicitly excluded.

## Sizing

Prefer Issues that a coding agent can complete in one focused PR. Split work when it spans independent adapters, architecture layers, or verification paths.

Do not create tiny file-level Issues merely to maximize agent count. Parallelism should follow real architectural independence.

## Dependency policy

An Issue is **ready** when every hard dependency's required implementation/contract is present in
`main` and no active PR owns the same capability boundary. A merely closed/duplicate Issue is not
evidence that its contract was merged; follow the replacement dependency explicitly.

Coding agents may work in parallel on siblings with a common merged dependency.

Example:

```text
fixture + 1C CI
      |
      v
stable tool contracts
   /       \
workspace  task-state
   \       /
    orchestrator
      |
Designer + Enterprise verification
      |
retry/verifier loop
```

## Required early backlog areas

### Infrastructure

- deterministic source fixture for 1C;
- fixture import into fresh temporary infobase;
- real dump/read/edit/load/check smoke test;
- normalized integration diagnostics.

### Tool adapters

- code/configuration discovery;
- dump/read/write/load operations;
- Designer checks / database update;
- Enterprise acceptance execution;
- Git workspace diff/rollback.

### Agent core

- persistent task state and attempt history;
- structured plans and acceptance criteria;
- execution loop;
- verifier;
- failure -> diagnose -> fix -> retest;
- stopping/repetition protection;
- final report.

### 1C breadth

- common BSL changes;
- metadata attributes;
- managed forms;
- common modules/subscriptions where needed;
- realistic end-to-end benchmark.

## Verification policy

If an Issue claims only pure orchestration/state behavior, deterministic unit tests are sufficient.

If an Issue claims interaction with 1C, it must include a real integration path on the Windows self-hosted runner in addition to mocked unit tests.

A PR cannot satisfy a real-platform acceptance criterion by documenting that it "should work".

## Agent assignment

When multiple agents are used:

- give each an `AGENT_ID`;
- let each inspect open Issues/PRs before claiming work;
- allow multiple simultaneous PRs when dependency and file/capability conflicts are absent;
- when an agent is waiting on real 1C CI/review, it may work on another independent ready Issue;
- never invent an API from an unmerged dependency just to stay busy.

## SaaS commercialization gate

The old "defer SaaS until the technical core works" gate has been satisfied and is retired. The
commercial target is now:

```text
#218 architecture/protocol
   |\
   | +--> #219 cloud runtime ----+
   +----> #205 customer worker   +--> #221 web UI
   +----> #220 security ---------+
```

Downstream productization must preserve #218 rather than inventing transport-shaped tool APIs:
the cloud owns the agent/model/task lifecycle; the worker owns privileged 1C/native execution;
connectivity is outbound by default; local credentials stay local; ambiguous mutation is reconciled
instead of blindly replayed.

#222 distribution and #225 operations are required before external customer beta. #223 billing is
required before paid beta. #224 is the first true SaaS technical release gate. Production-base
automation, direct DBMS manipulation and generic remote administration remain separate non-goals.
