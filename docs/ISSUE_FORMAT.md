# Implementation Issue format

Implementation Issues in this repository use the same engineering shape as the mature task format used in `Lesha-man/IELTSTutor`, adapted to this project's 1C/runtime boundaries.

The checked-in template is `.github/ISSUE_TEMPLATE/implementation.md`.

## Required sections

A normal implementation Issue should contain, when applicable:

1. `[Area]` title prefix.
2. `Goal` — product/engineering outcome.
3. `Current behavior` — relevant existing state.
4. `Required behavior` — end-to-end behavior after completion.
5. `Dependencies` — hard `Depends on` Issue numbers; dependency means implementation merged to `main`.
6. `Parallel execution` — `Parallel safe`, affected resources and conflicts.
7. `Scope` — allowed and forbidden paths/boundaries.
8. `Requirements` — concrete implementation contract.
9. `Acceptance criteria` — observable checkbox outcomes and exact CI expectation.
10. `Edge cases` — important race/failure/boundary behavior.
11. `Out of scope` — explicit exclusions.
12. `Validation` — exact commands/tier requirements.
13. `Implementation notes` — important architecture/tooling guidance that is not itself an acceptance criterion.

## Dependency rules

`Depends on #N` means Issue `#N` is not satisfied by an open PR or an unmerged branch. The dependency is ready only after its implementation is merged into `main` and the dependent agent has refreshed current repository state.

Related future integration work may be mentioned separately when it must not block parallel construction.

## Parallel-work rules

`Parallel safe: yes` means the Issue was intentionally shaped so it may be developed alongside other ready Issues, subject to current PR/file/resource conflicts.

`Parallel safe: no` means the Issue owns a central shared path or depends on behavior that should stabilize before another agent modifies the same area.

The field is guidance, not permission to ignore a newly opened conflicting PR. Coding agents must inspect current claims and PRs immediately before claiming work.

## Scope rules

Allowed paths communicate expected ownership and help agents detect conflicts early. They are not a reason to leave a correct implementation broken when one small adjacent change is genuinely required; such a change must be necessary, tested and documented in the PR.

Forbidden paths and explicit `Out of scope` items are hard boundaries unless the user or authoritative Issue is updated.

## Acceptance rules

Acceptance criteria describe evidence, not activity. Examples of insufficient completion claims:

- code was written;
- XML was generated;
- a load command returned zero;
- a PR exists;
- a model said the task was fixed.

When an Issue claims a real 1C capability, acceptance must include real-platform evidence on the disposable TEST path unless the Issue itself explicitly defines a narrower contract.

## CI failure contract

The coding agent should use repository-generated diagnostic artifacts before asking the user for raw logs:

- `python-ci-results` for install/Ruff/format/mypy/pytest, JUnit, environment and Ruff autofix patches;
- `onec-smoke-results` for real 1C platform diagnostics.

A deterministic CI failure should be diagnosed and corrected, not blindly re-run.