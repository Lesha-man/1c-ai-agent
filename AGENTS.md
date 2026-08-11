# AGENTS.md

## Purpose

Build the smallest reliable autonomous 1C development loop through small, reviewable, reversible changes. Keep the repository deterministic, testable, and safe around 1C processes, filesystem state, external tooling, and customer data.

The foundation exists to make incorrect architectural or integration changes visible in CI before they reach later orchestration work.

## Know which agent you are

You are a **coding agent developing this repository**. You are not the future runtime 1C developer agent.

The product under development will eventually receive end-user 1C tasks and execute them autonomously. Repository fixtures and disposable infobases exist only to develop and integration-test that product.

## Required workflow

1. Read the full Issue, this file, `README.md`, `docs/ARCHITECTURE.md`, `docs/DEVELOPMENT.md`, and any relevant contracts before editing.
2. Confirm every hard `Depends on` dependency is merged into `main`. Do not implement against an imagined future API unless the Issue explicitly allows parallel scaffolding.
3. Check open PRs, claims, touched paths, and nearby work before claiming an Issue. Do not duplicate another agent's active implementation.
4. Turn every acceptance criterion into a concrete implementation/verification checklist before coding.
5. Stay inside the Issue's `Allowed paths` and respect `Forbidden paths`.
6. Inspect nearby implementations, interfaces, tests, fixtures, CI scripts, and documentation before changing behavior.
7. Search for an existing abstraction, helper, fixture, result type, adapter, constant, or lifecycle primitive before adding a new one.
8. Prefer extending or parameterizing an existing implementation over creating a parallel implementation.
9. Make the smallest coherent change that fully satisfies the Issue. Do not broaden scope because adjacent work looks useful.
10. Add or update deterministic tests for every behavior change, including meaningful failure paths.
11. Run every applicable mandatory verification command after the final code change, not only during development.
12. Inspect the final diff, test output, CI artifacts, review findings, and current `main` directly before claiming completion or merging.

## Mandatory verification

For Python changes, the normal mandatory sequence is:

```bash
python -m ruff check .
python -m ruff format --check .
python -m mypy .
python -m pytest -m "not integration"
```

Run focused tests while developing, but repeat the complete applicable sequence after the final change.

When an Issue changes or claims real 1C behavior, also require the applicable real-platform verification, normally:

```bash
python -m pytest -m "integration and onec"
```

If temporary-infobase lifecycle, 1C discovery, fixture loading, Designer invocation, or the Windows integration harness changes, the repository's real `1C Smoke` workflow must pass on the **exact PR head**.

If a command cannot run in the current environment, do not silently replace it with a mock or claim success. Use the configured CI/self-hosted runner, inspect its result/artifacts, and report the exact environmental blocker if verification is still unavailable.

A queued run, green setup step, successful process exit, or uninspected artifact is not verification by itself.

## Architecture boundaries

- `agent/`: planning, orchestration, task state, verification, retry policy, and completion decisions.
- `tools/`: stable internal capability contracts exposed to the product agent.
- `integrations/`: adapters for `1C_mcp`, `cc-1c-skills`, Designer/CLI, and other third-party/open-source tooling.
- `fixtures/onec/`: deterministic repository-controlled 1C integration fixture sources.
- `scripts/ci/`: Windows/1C discovery, disposable-infobase lifecycle, and CI helpers.
- `tests/`: deterministic unit, regression, and real integration tests.

Keep dependency direction explicit:

```text
agent -> tools <- integrations
```

The product-agent layer must depend on stable semantic capabilities such as dump/read/load/check/test operations, not provider-specific commands.

Do not leak direct `1C_mcp` command names, `cc-1c-skills` internals, PowerShell implementation details, executable paths, transport payloads, or third-party result objects into `agent/`.

Do not add a generic `call_tool(name, json)` escape hatch to the product-agent boundary. Unsupported behavior must surface explicitly through capability discovery or structured failure types.

Wire concrete adapters at composition boundaries. Avoid global mutable service instances and hidden side effects at import time.

Preserve public/internal contracts unless the current Issue explicitly changes them. When a contract changes, update its documentation and tests in the same PR.

## 1C integration rules

- Real integration tests run only against disposable TEST/dev infobases created for the run.
- Never require a human to manually prepare, preserve, or repair the authoritative CI TEST database.
- The repository fixture is the source of truth. CI creates a fresh run-specific infobase and removes it afterward.
- Never point automated integration tests at a production/customer infobase.
- Prefer official 1C CLI/Designer mechanisms and proven existing open-source tooling over reimplementing 1C formats or platform behavior.
- Prefer the smallest safe operation: partial object/module dump/load over full configuration round-trips when supported.
- Do not hard-code local 1C installation paths in product code. Use configuration/platform discovery; CI may pin a bootstrap default where needed.
- Treat `UpdateDBCfg` and other structural mutations as explicit operations, not incidental side effects.
- A successful load or zero process exit is not task completion. Require authoritative evidence of the expected state plus the applicable configuration/runtime/acceptance verification.
- Preserve native 1C diagnostics needed to understand failure, but keep them bounded and behind repository-owned result/evidence types.

## Testing rules

- Unit tests must not require a real 1C installation, network service, customer configuration, or interactive desktop session.
- Use deterministic fakes and repository fixtures; control time and randomness where relevant.
- Use temporary directories and disposable infobases for filesystem/platform tests.
- Add unit tests for behavior, integration tests for crossed boundaries, regression tests for defects, and failure-path tests for lifecycle/safety behavior.
- Cover meaningful normal cases, boundaries, invalid input, timeouts, cancellation, locks/session conflicts, partial mutation, retries, idempotency, cleanup, and terminal/unknown states when relevant to the Issue.
- Prefer table-driven/parametrized tests when multiple cases exercise the same invariant.
- A mocked test is not sufficient when the Issue explicitly claims a real 1C capability; add or update the real integration path.
- Do not delete, skip, weaken, broadly mock, or rewrite assertions merely to make CI pass.
- Never replace a failing assertion with a skip, placeholder, or unexplained TODO.
- Keep real-platform tests behind the repository's `integration` / `onec` markers so normal unit CI remains independent of 1C.

## Code quality

- Reuse existing implementations whenever they satisfy the requirement.
- When a new abstraction is genuinely necessary, keep it narrow and explain why the existing one cannot be safely reused or extended.
- Avoid speculative optimization and speculative architecture. Prefer the simplest design that satisfies current acceptance criteria and preserves the intended dependency direction.
- Keep public/internal APIs typed and document invariants where behavior is not obvious.
- Avoid `Any`, unchecked casts, blanket ignores, broad exception swallowing, silent fallback, and unstructured provider errors unless there is a documented boundary reason.
- Use named constants or typed configuration for repeated domain-significant values.
- Keep blocking subprocess, filesystem, COM, network, and CPU-heavy work out of async event loops unless explicitly isolated.
- Do not duplicate source-of-truth mappings for capabilities, failure taxonomy, fixture metadata, lifecycle policy, or verification rules.

## Reliability, cleanup, and safety

- Preserve actionable diagnostics instead of swallowing tool errors.
- Distinguish invalid input, unavailable capability, startup failure, timeout, lock/session conflict, source validation, load/check/update/test failure, and unknown execution state where the boundary supports it.
- Retry only failures classified as transient/retryable, with bounded attempts and backoff owned by the appropriate orchestration layer.
- Do not retry validation errors, unsupported capabilities, authentication/configuration errors, or known terminal failures as if they were transient.
- If an operation may have partially mutated state, report that ambiguity explicitly and reconcile/verify before retrying.
- A failed verification must feed its diagnostics and relevant evidence/diff into the next corrective attempt.
- Detect repeated identical failures and stop instead of looping forever.
- Retain or establish a recoverable baseline before destructive changes.
- Processes started by the repository must have bounded lifetimes and explicit ownership. On timeout, terminate only owned processes and still execute cleanup when possible.
- Cleanup may delete only run-owned disposable paths. Never recursively remove caller-owned, pre-existing, repository, filesystem-root, or ambiguous directories.
- Keep diagnostics outside disposable paths that cleanup removes.
- Close subprocesses, files, sessions, COM objects, servers, and other external resources cleanly on success and failure.

## Security and data handling

- Never commit `.env` files, credentials, customer databases, production dumps, logs containing secrets, caches, generated CI artifacts, or local dependency directories.
- Never expose or log secrets, access tokens, full customer configuration contents, or unnecessary raw provider payloads.
- Use synthetic/repository-controlled fixture data in normal CI.
- Treat customer/production-base automation as out of scope unless an Issue explicitly introduces and secures it.

## Parallel-agent and Git rules

- Use one feature branch per implementation Issue/PR.
- One implementation PR should represent one coherent Issue. Do not mix unrelated refactors or dependency upgrades into it.
- Multiple PRs may be active in parallel only when their dependency graph and touched architectural areas are genuinely independent.
- Do not claim an Issue already being actively implemented by another agent.
- If an Issue is blocked on another PR, CI result, or external review, work on another independent ready Issue rather than inventing missing APIs.
- Before finalizing, refresh current `main`, dependency status, open PRs, and conflict-prone paths.
- If `main` changed, integrate the new state safely and rerun affected verification before merge.
- Do not force-push/rewrite shared history merely to make branch history prettier.

## Scope discipline

Do not add GUI, installer, SaaS, billing, production-base automation, advanced privacy/DLP, customer deployment, or unrelated product polish unless the current Issue explicitly requires it.

Do not implement downstream planner/orchestrator behavior inside a lower-level foundation Issue merely because the future consumer is known.

Prefer creating/proposing a follow-up Issue over silently expanding the current one.

## Pull requests and definition of done

A PR is complete only when all applicable requirements below are true:

- the Issue and acceptance criteria are fully addressed within allowed scope;
- architecture boundaries and public/internal contracts are preserved or intentionally documented;
- deterministic tests cover the requested behavior and relevant failure paths;
- all applicable mandatory Python checks pass on the exact final head;
- real 1C verification passes on the exact final head when the PR claims real-platform behavior;
- CI artifacts/logs required as evidence have been inspected, not merely uploaded;
- review findings are addressed with code/tests where needed and discussion threads are resolved;
- if the active workflow requires Codex review, the final review must target the current head after the last substantive fix; stale review on an older SHA is not sufficient;
- documentation is synchronized with changed architecture, contracts, assumptions, fixtures, or operational behavior;
- there are no secrets, generated artifacts, placeholder implementations, unexplained TODOs, weakened tests, or dead code introduced by the PR;
- current `main` and mergeability have been rechecked immediately before merge.

The PR description should state:

- the Issue it closes or advances;
- concise design summary;
- changed architecture/API surface;
- tests added or updated;
- exact checks and exact-head CI/1C results;
- real 1C evidence when required;
- review findings/fixes when relevant;
- explicit blockers or follow-ups.

A created file, pushed commit, queued CI run, successful load, mock response, green stale SHA, or uninspected tool result is **not** completion.
