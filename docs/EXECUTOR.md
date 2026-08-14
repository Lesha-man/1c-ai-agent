# First code-only executor

Issue #25 introduces the first bounded autonomous execution slice after discovery and planning.
It is deliberately narrower than the later mutation classifier and repair loop.

## Boundary

`agent.executor.CodeExecutor` consumes the current validated planner `Plan`, a tuple of exact
`SourceEdit` replacements, repository-owned `OneCTools`, and the `Workspace` contract. The core
executor does not import a native 1C provider, MCP SDK, 1C installation path, or generic tool-name
dispatch.

The first slice accepts only main-configuration code-only BSL source edits. Extension source paths,
metadata/form plans, retry attempts, unresolved discovery steps, `UpdateDBCfg`, Enterprise
scenarios, unsupported semantic capabilities, and multi-object load scopes are rejected before
source mutation. Issue #26 owns evidence-backed mutation classification and database-update
routing; #27 owns acceptance verification and bounded failure-to-fix retries.

## Durable plan identity

Planning persists a SHA-256 digest over the complete canonical executable `Plan` as durable
implementation evidence linked from the current `PlanRevision`. Before inspecting capability
availability or creating a workspace snapshot, the executor recomputes that digest and requires an
exact match. Matching task/plan IDs alone are therefore insufficient to substitute resources,
steps, capabilities, verification, or other plan content.

Old task states without the canonical digest fail closed rather than executing an unbound plan.

## Attempt sequence

For one authorized attempt the executor:

1. checks the durable TaskState/plan identity and digest before capability-derived blockers;
2. checks semantic capability effects, required capability availability/reasons, partial-load
   support, and exact source-resource scope;
3. validates attempt metadata, then captures the immutable task baseline and attempt snapshot
   before the first write;
4. verifies the caller-provided pre-edit SHA-256, rejects byte no-ops, and invokes semantic
   `write_text` only for plan-authorized BSL paths;
5. records the normalized tool outcome in the in-progress `AttemptRecord` before any later semantic
   operation, then reads the workspace back and requires the exact requested bytes;
6. records pre/post SHA-256 evidence plus bounded workspace diff/stat evidence and rejects any
   changed or tool-reported resource outside the plan scope;
7. invokes one semantic partial `load_changes` for the single owning metadata object, requires the
   returned operation/scope/affected resources to match that call, and records the outcome before
   continuing;
8. runs one required semantic `check_configuration`, again requiring the returned operation/scope;
9. re-attests every authorized source file byte-for-byte after load/check, records the final diff,
   finishes the attempt, and transitions the task to `verifying`, never `completed`.

`TaskState.record_attempt_progress()` makes in-progress tool outcomes/diff references serializable
without finishing the attempt. The existing TaskState codec needs no schema-version change.

## Evidence and failure policy

Long normalized provider diagnostics are preserved completely as ordered, bounded durable evidence
chunks before `ToolOutcome.bounded()` truncates its inline copy. The outcome references those
chunks, so truncation never silently discards the remainder.

Failure diff evidence is captured before any source rollback. If the failed-state diff itself cannot
be produced, the attempt is classified unknown and blocked at the safety boundary instead of
pretending evidence is complete.

Failures before a known infobase mutation restore the attempt workspace snapshot when restoration
is safe. A load failure that explicitly reports `NOT_MUTATED` also permits source rollback. Once a
load may have mutated the infobase, source is preserved so diagnostics and diff remain aligned with
the attempted state.

A successful or known-mutated semantic operation must report the exact authorized affected
resources. Wrong operation tags, broader scopes, missing known-mutated affected resources,
unauthorized workspace mutations, or final source-byte drift all block at the safety boundary.
Unknown mutating results are never replayed or rolled back as though the infobase state were known.

Designer success is not task completion. Acceptance evidence and final completion remain the
responsibility of the verifier in #27.

## Real 1C gate

The integration test uses a disposable fresh file infobase and the repository fixture. It creates the
durable plan through the production planning-state seam, dumps one CommonModule, applies the
executor edit through the workspace, performs the targeted MCP partial load, runs the official CLI
Designer configuration check, and then re-dumps the same object from the infobase to prove the
marker was actually loaded. The test asserts that `UpdateDBCfg` is never called for this code-only
attempt.
