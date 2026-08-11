# Backlog design

This document is the contract for generating GitHub Issues for coding agents.

## Current backlog status

Issues created before this repository bootstrap was stabilized are planning drafts, not an authoritative agent queue. Before multi-agent development starts, regenerate/rewrite the product backlog from the architecture and test contracts in this repository and close/supersede stale drafts.

Infrastructure work that validates the fixture and Windows 1C CI may remain as active bootstrap work.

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

An Issue is **ready** when all hard `Depends on` Issues are merged/closed and no active PR owns the same capability boundary.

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

## Productization gate

Do not generate GUI, installer, billing, SaaS, customer deployment, production-base automation, or broad enterprise features until a benchmark demonstrates the autonomous technical core on real 1C tasks.
