# Durable task state

Issue #16 defines the product agent's durable source of truth for lifecycle, plans, attempts, evidence, acceptance criteria, mutation reconciliation, blockers, and terminal outcomes. The model is provider-neutral and contains no native MCP names, provider SDK objects, credentials, hidden chain-of-thought, or persistence-backend policy.

## Versioned persistence

`agent.state.TaskState` uses `TASK_STATE_SCHEMA_VERSION = 1`. `to_dict()` / `to_json()` emit a deterministic representation, while `from_dict()` / `from_json()` validate the complete shape and every cross-reference before returning state. Unknown versions or fields, malformed enum/timestamp values, broken evidence references, invalid revision/order history, and contradictory terminal state fail with `TaskStateError` rather than being silently reinterpreted.

Task updates return new frozen values. The user goal, plans, attempts, superseded criterion revisions, evidence, and reconciliation records are preserved rather than rewritten after later retries.

## Lifecycle and terminal outcomes

The model distinguishes active `created`, `discovering`, `planning`, `executing`, `verifying`, and `retrying` states; resumable `blocked` and `needs-human`; and terminal `completed`, `failed`, `cancelled`, and `unsupported` outcomes.

Only one attempt may be active. A task cannot enter a terminal state while an attempt is still in progress, and terminal task state cannot later be mutated. Blocking states require a typed `Blocker`. `failed` requires a structured `TaskFailure` with a stable failure class, retryability, bounded summary, and optional evidence references so resume/final reporting never has to infer failure semantics from prose.

## Acceptance criteria, revisions, and evidence

Each current acceptance criterion has a stable ID and monotonically increasing revision. Clarification creates a new unverified current revision and moves the previous frozen revision into `criterion_history`; historical attempts may therefore continue to reference exactly the criterion revision they actually verified.

Implementation evidence and acceptance evidence are distinct. Acceptance evidence is bound to both criterion ID and criterion revision. A `PASSED` current criterion or attempt verification requires matching authoritative acceptance evidence; implementation evidence, non-authoritative evidence, evidence for another criterion, or evidence for another revision cannot prove PASS.

Completion requires at least one **required** current criterion and every required current criterion must pass. Optional criteria may remain unknown.

## Final-state verification freshness

A historical PASS is not automatically valid after a later mutation. Tool outcomes record a timestamped mutation state, and an attempt that claims `changed_resources` must contain a corresponding timestamped mutating outcome. When the task completes, every required PASS must have matching authoritative acceptance evidence recorded at or after the latest effective mutation. This prevents a retry from changing the configuration and then reusing acceptance evidence from an older state.

## Unknown mutation reconciliation

A timed-out/ambiguous mutating tool call is preserved forever as `MutationState.UNKNOWN`; history is never rewritten to pretend the original result was known. A separate `MutationResolution` can later reconcile that exact attempt/operation to `known-succeeded` or `known-failed`, with its own timestamp and mandatory evidence.

Completion rejects every unknown mutation that has no valid resolution. Once authoritative reconciliation is recorded, the old unknown outcome remains visible for audit while no longer permanently blocking a later verified completion.

## Tool outcomes and bounded diagnostics

`ToolOutcome` preserves stable tools-layer `FailureKind` and `Retryability` for every non-success result, along with status and mutation state. Unknown-state outcomes require the tools-layer unknown-state classification and cannot be marked safely retryable; cancelled outcomes retain the cancellation failure class.

Canonical task state stores only bounded diagnostic excerpts (`MAX_TOOL_DIAGNOSTIC_CHARS`). `ToolOutcome.bounded()` truncates oversized text and marks `diagnostic_truncated`; truncated diagnostics require referenced evidence so full native output can live in a controlled artifact instead of expanding every state snapshot or leaking unrelated data into model context.

## Attempts and plans

`PlanRevision` keeps ordered immutable plan provenance. `AttemptRecord` keeps attempt number/ID, plan revision, start/finish timestamps, intended and changed resources, normalized tool outcomes, diff evidence, per-criterion verification results, and bounded failure diagnosis. Failed attempts remain immutable after a later retry succeeds.

The state model records retry-relevant facts but does not choose retry strategy. Attempt count is bounded by `max_attempts`; later retry/orchestrator work owns decisions about whether another attempt is appropriate.

## Verification

Unit regressions cover deterministic serialization/resume, lifecycle legality, terminal-attempt closure, criterion revision history, exact acceptance-evidence provenance, final-state freshness after retries, unknown-mutation reconciliation, structured tool/task failures, bounded diagnostics, immutable failed attempts, retry budgets/order, malformed schemas, blockers, and completion gates.

Issue #16 is a pure product-state contract and performs no real 1C operation, so it does not require a real-1C gate.
