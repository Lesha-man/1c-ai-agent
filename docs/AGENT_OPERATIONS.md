# Coding-agent operations

This document defines how multiple coding agents should work on this repository after the implementation backlog is generated.

## Identity

Each agent receives one stable `AGENT_ID`, for example:

```text
chatgpt-code-agent-1
chatgpt-code-agent-2
```

Use the exact ID in claim comments and PR bodies.

## Claim protocol

Before starting new work, an agent must inspect:

- open Issues and their `Depends on` entries;
- open PRs;
- Issue comments for an existing claim;
- current `main` architecture/contracts.

To claim an Issue, add a comment containing:

```text
CLAIMED_BY: <AGENT_ID>
```

Do not claim an Issue that already has an active claim/PR unless the previous claim is clearly abandoned or the user explicitly reassigns it.

Custom GitHub labels are optional; the claim marker is authoritative so the workflow does not depend on repository-specific labels.

## PR protocol

Every coding-agent PR body must contain:

```text
AGENT_ID: <AGENT_ID>
```

and reference the Issue being implemented.

Use one feature branch per Issue/PR. An agent may have up to two active PRs when one is blocked only on CI/review and the second Issue is genuinely independent and ready.

Do not start a second PR merely to bypass an unresolved design dependency.

## Selecting work

Priority order:

1. continue your own active PR when actionable work remains;
2. address CI/review feedback on your PR;
3. if your PR is waiting on external CI/review, select another independent ready Issue;
4. otherwise select the earliest/highest-priority ready Issue whose hard dependencies are merged and which has no active claim/conflicting PR.

An Issue is not ready merely because its files can be edited. Its declared architectural dependencies must be merged.

## Waiting on real 1C CI

The Windows 1C integration runner is intentionally serialized. A queued real-1C job does not block other agents from running GitHub-hosted unit CI or working on independent Issues.

Do not duplicate/desynchronize the 1C fixture to gain parallel integration capacity. Queue real integration runs until a future architecture explicitly introduces isolated runner capacity.

## Main branch changes

Before finalizing a PR, inspect changes merged to `main` since the branch started. Incorporate them when they affect interfaces, fixture contracts, CI, or touched files.

Avoid speculative implementations against APIs that exist only in another unmerged PR.

## Review/CI loop

A PR is not done when code is pushed.

The agent should continue until:

- required unit checks pass;
- required Windows 1C integration checks pass;
- actionable review feedback is resolved;
- acceptance criteria are demonstrated;
- no unresolved blocker remains that the agent can fix itself.

If a CI failure is flaky/infrastructure-only, preserve evidence and retry appropriately. If it is deterministic, diagnose and change the implementation before retrying blindly.

## User intervention

Ask for human action only when the task genuinely depends on information or access unavailable to the repository/runner. Do not ask the user to manually create 1C test data or click through Configurator when the task can be automated as part of the fixture/harness.
