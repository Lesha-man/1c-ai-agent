# Acceptance verification and corrective retry loop

Issue #27 defines the canonical execute → verify → diagnose → correct → retest loop for
the product agent. The loop is provider-neutral: `agent/` depends only on repository-owned
`tools.onec` and `tools.model` contracts and never on native MCP/provider SDK objects.

## Verification authority

`agent.verifier.AcceptanceVerifier` consumes the current `TaskState`, the exact durable
plan revision, repository-owned semantic 1C tools, and optional deterministic
application-owned assertions for source/static checks.

Every required current acceptance criterion produces one explicit verification outcome:

- `passed` only with matching authoritative acceptance evidence;
- `failed` for a deterministic negative verification result;
- `blocked` when evidence needed to decide is absent or unsafe to interpret;
- `unsupported` when the required semantic capability is unavailable;
- `unknown` when a mutating operation has an ambiguous final state;
- `cancelled` when verification was cancelled.

Designer verification calls `check_configuration`; Enterprise verification calls the
declared `run_test` scenario; database verification consumes the current attempt's
`update_database` outcome. Source/static verification requires an application-owned
`VerificationAssertion`; the verifier never invents PASS when no deterministic oracle
was supplied.

Verification operations are appended to the latest attempt with their normalized
`ToolOutcome`. This is important for Enterprise checks because `run_test` is an infobase
mutation capability: a timeout/unknown result therefore remains visible to the durable
unknown-mutation completion gate. Acceptance evidence is recorded separately and is
bound to criterion ID, criterion revision, and verification kind.

`TaskState` remains the final authority for completion. The verifier requests
`completed` only after every required criterion passes; state validation additionally
rejects stale PASS evidence or unresolved unknown mutations after the latest effective
mutation.

## Corrective context and model output

`agent.retry.RetryController` applies deterministic safety gates before invoking the
model. It stops before a model turn for ordinary execution-attempt exhaustion, repeated
deterministic failure signatures, equivalent-state cycles, unsupported/blocked
verification, or unreconciled unknown mutation. A retryable, proven non-mutating
Enterprise startup failure is the narrow exception to execution-attempt exhaustion:
it may consume the separately bounded repair decision needed to request a
verification-only rerun, but it may not authorize another source-edit attempt.

The model receives a bounded context containing:

- exact failed criterion IDs/outcomes and bounded diagnostics;
- current source paths, hashes, and bounded source snippets;
- current diff evidence and recent attempt/diff history;
- normalized mutation outcomes and mutation-classification evidence;
- allowed semantic capabilities;
- selected skill provenance already recorded in task evidence;
- remaining attempt budget.

The model must return the strict structured correction schema from the repository-owned
model gateway: decision, diagnosis, justification, cited evidence IDs, source edits,
and an explicit `verification_only` flag. Returned edits are validated against the
plan-authorized BSL paths and current source hash. A retry must contain a material edit
or a justified verification-only rerun; no-op edits and deterministic-failure
verification-only reruns are rejected before execution.

## Stable failure and cycle policy

Verification failures are normalized into a stable SHA-256 signature from criterion ID,
outcome, and bounded normalized diagnostics. Attempt history stores that signature in
`failure_diagnosis`. Repeating the same deterministic failure on a later attempt stops
the loop without another model turn.

The retry controller also detects an A/B/A/B equivalent-state cycle using durable diff
evidence IDs. Attempt exhaustion, repeated failure, cycle detection, model-turn
exhaustion, and time-budget exhaustion produce explicit terminal outcomes instead of
continuing indefinitely.

## Durable budgets

`TaskState.max_attempts` is the durable execution-attempt budget. The orchestrator also
stores a single `agent.orchestrator.repair-budget` implementation-evidence record with
the maximum repair-model turns and loop seconds. Each continuing repair model turn is
recorded as `agent.orchestrator.repair-model-turn`, so a restarted orchestrator cannot
silently regain turn budget. The budget evidence timestamp is the durable wall-clock
anchor; an in-process monotonic clock supplies the complementary current-run limit.

Verification-only reruns have a separate bounded evidence count. They are allowed only
when the structured model decision explicitly requests one and deterministic failed
criteria do not require a source correction. A failed Enterprise startup operation is
eligible only when its normalized outcome proves `retryability=safe` and a non-mutating
final state; ambiguous mutation state still requires reconciliation instead.

## Unknown mutation and disposable TEST policy

Unknown mutating state is never blindly replayed. The deterministic retry gate returns
`reconcile_required`. Without an explicitly configured
`DisposableFixtureReconciler`, the orchestrator stops as blocked and rolls source back
to the task baseline.

A reconciler is an application/integration-owned TEST-only policy. It may recreate the
disposable fixture/infobase and reconcile the exact unknown
`attempt_id/operation_id`, but it must return a still-`verifying` `TaskState` in which
every unknown mutation is backed by the existing `MutationResolution` evidence rules.
The core loop verifies that invariant before allowing another model correction or
attempt. Production/shared infobases must not configure this policy.

## Rollback and evidence retention

A final failed, blocked, unsupported, or needs-human repair outcome rolls the workspace
back to its task baseline. Diagnostic artifacts, attempts, normalized tool outcomes,
acceptance evidence, failure signatures, and budget records remain in `TaskState` for
audit/reasoning. The core does not guess how to roll back an infobase; integration code
must use disposable reconstruction/reconciliation when that operation is authoritative.

A later successful retry creates a new attempt. Earlier failed attempts are not
rewritten, and every required criterion is reverified against the final mutated state.

## Tests

Deterministic tests cover first-attempt success, Designer failure followed by source
correction, Enterprise behavioral failure followed by correction, no-op rejection,
attempt exhaustion, unsupported verification, unknown mutation blocking/reconciliation
requirements, repeated failure signatures, equivalent-state cycles, and persisted time
budget exhaustion. They also cover a retryable non-mutating Enterprise startup failure
using one verification-only rerun without consuming another execution attempt.

The real-1C integration regression uses a fresh disposable fixture infobase. It loads a
deliberately invalid module implementation, observes a real Designer failure, applies
the scripted corrective source edit through the same orchestrator, reloads/rechecks,
then re-dumps the fixture and verifies the corrected source.
