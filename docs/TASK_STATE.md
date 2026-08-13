# Durable task state

Issue #16 defines the product agent's durable source of truth for lifecycle, plans,
attempts, evidence, acceptance criteria, mutation reconciliation, blockers, and
terminal outcomes. The model is provider-neutral and contains no native MCP names,
provider SDK objects, credentials, hidden chain-of-thought, or persistence-backend
policy.

## Versioned persistence

`agent.state.TaskState` uses `TASK_STATE_SCHEMA_VERSION = 1`. `to_dict()` /
`to_json()` emit a deterministic representation, while `from_dict()` / `from_json()`
validate the complete shape and every cross-reference before returning state.
Unknown versions or fields, malformed enum/timestamp values, broken evidence
references, invalid revision/order history, and contradictory terminal state fail
with `TaskStateError` rather than being silently reinterpreted.

Task updates return new frozen values. The user goal, plans, attempts, superseded
criterion revisions, evidence, and reconciliation records are preserved rather than
rewritten after later retries.

## Lifecycle and terminal outcomes

The model distinguishes active `created`, `discovering`, `planning`, `executing`,
`verifying`, and `retrying` states; resumable `blocked` and `needs-human`; and
terminal `completed`, `failed`, `cancelled`, and `unsupported` outcomes.

Only one attempt may be active. A task cannot enter a terminal state while an
attempt is still in progress, and terminal task state cannot later be mutated.
Attempts are chronological and non-overlapping; every normalized tool outcome must
have a timestamp inside the attempt that owns it. An unsuccessful attempt must keep
a bounded diagnosis or evidence-bearing normalized result so retry logic never has
to infer a previous failure from an empty history record.

Blocking states require a typed `Blocker`. `failed` requires a structured
`TaskFailure` with a stable failure class, retryability, bounded summary, and optional
evidence references.

## Acceptance criteria, revisions, and evidence

Each current acceptance criterion has a stable ID and monotonically increasing
revision. Clarification creates a new unverified current revision and moves the
previous frozen revision into `criterion_history`; historical attempts may therefore
continue to reference exactly the criterion revision they actually verified.

Implementation evidence and acceptance evidence are distinct. Acceptance evidence
is bound to criterion ID, criterion revision, and the required `VerificationKind`.
Every concrete criterion result (`passed`, `failed`, `blocked`, or `unsupported`)
requires matching acceptance evidence; PASS additionally requires at least one
matching authoritative item. Implementation evidence, evidence for another
criterion/revision, or evidence from the wrong verification layer cannot be
substituted.

Completion requires at least one **required** current criterion and every required
current criterion must pass. Optional criteria may remain unknown.

## Final-state verification freshness

A historical PASS is not automatically valid after a later mutation. Tool outcomes
record a timestamped mutation state, and an attempt that claims `changed_resources`
must contain a corresponding timestamped mutating outcome. When the task completes,
every required PASS must have matching authoritative acceptance evidence recorded at
or after the latest effective mutation. This prevents a retry from changing the
configuration and then reusing acceptance evidence from an older state.

## Unknown mutation reconciliation

A timed-out or otherwise ambiguous mutating tool call is preserved as
`MutationState.UNKNOWN`; history is never rewritten to pretend the original result
was known. A separate `MutationResolution` can reconcile that exact
`attempt_id/operation_id` to `known-succeeded` or `known-failed`.

Reconciliation requires implementation evidence explicitly bound to the same
attempt and operation. Its evidence timestamp must fall after the ambiguous tool
outcome and no later than the resolution record. Unrelated edit/load evidence cannot
clear the unknown-mutation completion gate.

## Tool outcomes and bounded diagnostics

`ToolOutcome.capability` is the repository-owned `tools.onec.CapabilityName`, never a
provider-native MCP command or arbitrary string. Non-success outcomes preserve
stable tools-layer `FailureKind` and `Retryability` and retain the tools contract's
status/failure, domain-capability, retryability, read-only, startup, terminal-failure,
and unknown-mutation invariants. This prevents persisted state from making a failure
look safely retryable when `tools.onec` would reject that classification.

Canonical task state stores only bounded diagnostic excerpts
(`MAX_TOOL_DIAGNOSTIC_CHARS`). `ToolOutcome.bounded()` marks truncation, and truncated
diagnostics require referenced evidence so full native output lives in a controlled
artifact rather than expanding state snapshots.

## Attempts and plans

`PlanRevision` keeps ordered immutable plan provenance. `AttemptRecord` keeps attempt
number/ID, plan revision, start/finish timestamps, intended and changed resources,
normalized tool outcomes, diff evidence, per-criterion verification results, and
bounded failure diagnosis. Failed attempts remain immutable after a later retry
succeeds.

The state model records retry-relevant facts but does not choose retry strategy.
Attempt count is bounded by `max_attempts`; later retry/orchestrator work owns the
decision about whether another attempt is appropriate.

## Verification

Unit regressions cover deterministic serialization/resume, lifecycle legality,
terminal-attempt closure, chronological attempts and outcome timestamps, criterion
revision history, exact acceptance-evidence provenance and verification kind,
final-state freshness after retries, operation-bound unknown-mutation reconciliation,
tools-layer failure/retryability/domain invariants, typed semantic capabilities,
bounded diagnostics, immutable failed attempts, retry budgets/order, malformed
schemas, blockers, and completion gates.

Issue #16 is a pure product-state contract and performs no real 1C operation, so it
does not require a real-1C gate.
