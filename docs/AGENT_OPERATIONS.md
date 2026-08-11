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

## Current CI capacity

The bootstrap setup currently uses one Windows self-hosted runner for both Python CI and real 1C integration jobs. That machine executes one job at a time, so Python and 1C checks may queue behind each other.

A queued job does not prevent an agent from working on another independent ready Issue. Do not duplicate or desynchronize the 1C fixture merely to gain parallel CI capacity.

Real 1C jobs also keep explicit repository-level serialization. Additional runner capacity can be introduced later without changing the claim/dependency rules in this document.

## CI failure workflow

Do not stop at a red check or ask the user for raw logs if the workflow already produced diagnostics.

For Python CI, inspect the `python-ci-results` artifact first. It includes:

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

If Ruff linting or formatting failed, also inspect:

```text
ruff-lint-fixes.patch
ruff-format.patch
ruff-autofix.patch
ruff-autofix-stat.txt
AUTOFIX.md
```

Prefer the combined `ruff-autofix.patch` when it cleanly addresses the failure. Review the patch before applying it, apply the equivalent changes to the PR branch, and rerun CI. Do not blindly retry a deterministic formatting failure.

For real 1C smoke/integration failures, inspect the `onec-smoke-results` artifact and preserve the platform/native diagnostic output when reasoning about the failure.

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
