---
name: Implementation task
about: Dependency-aware implementation task for coding agents
title: "[Area] "
labels: ""
assignees: ""
---

# <Imperative task title>

## Goal

<State the product/engineering outcome, not just the files to edit.>

## Current behavior

<Describe the relevant current repository/runtime behavior when it materially helps implementation. Omit only when there is genuinely no existing behavior to describe.>

## Required behavior

<Describe the end-to-end behavior that must be true after this Issue is complete.>

## Dependencies

Depends on:

* #<issue>

A dependency is complete only when its implementation PR is merged into `main`.

<Call out related Issues that integrate later but are intentionally not construction blockers.>

## Parallel execution

Parallel safe: yes | no

Affected resources:

* <resource/boundary>

Conflicts with:

* <resource/boundary or "none known">

## Scope

Allowed paths:

* `<path/**>`
* `tests/**`
* `docs/**`

Forbidden paths:

* <explicit non-goal or unsafe shortcut>
* <adjacent architecture owned by another Issue>

## Requirements

* <Concrete, testable implementation requirement.>
* <Preserve architecture boundaries and stable contracts.>
* <Specify failure behavior, diagnostics, cleanup, and compatibility where relevant.>

## Acceptance criteria

* [ ] <Observable outcome.>
* [ ] <Negative/failure-path outcome.>
* [ ] <Unit/integration evidence where applicable.>
* [ ] All applicable mandatory CI checks pass on the exact PR head.

## Edge cases

* <Important boundary/race/failure case.>

## Out of scope

* <Explicitly excluded work.>

## Validation

```powershell
python -m ruff check .
python -m ruff format --check .
python -m mypy .
python -m pytest -m "not integration"
# Add real 1C integration commands when this Issue claims a real platform capability.
```

## Implementation notes

* Prefer existing official 1C capabilities, `cc-1c-skills`, and `1C_mcp` behind repository-owned adapters rather than reimplementing them.
* Do not mark work complete because files were edited or loaded; acceptance evidence is authoritative.
