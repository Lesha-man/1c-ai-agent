# First code-only executor

Issue #25 introduces the first bounded autonomous execution slice after discovery and planning.
It is deliberately narrower than the later mutation classifier and repair loop.

## Boundary

`agent.executor.CodeExecutor` consumes the current validated planner `Plan`, a tuple of exact
`SourceEdit` replacements, repository-owned `OneCTools`, and the `Workspace` contract. The core
executor does not import a native 1C provider, MCP SDK, 1C installation path, or generic tool-name
dispatch.

The first slice accepts only code-only BSL source edits. It rejects metadata/form plans, retry
attempts, unresolved discovery steps, `UpdateDBCfg`, Enterprise scenarios, unsupported semantic
capabilities, and multi-object load scopes before source mutation. Issue #26 owns evidence-backed
mutation classification and database-update routing; #27 owns acceptance verification and bounded
failure-to-fix retries.

## Attempt sequence

For one authorized attempt the executor:

1. checks the durable `TaskState`/plan identity, acceptance criteria, semantic capability effects,
   required capability availability, partial-load support, and exact source-resource scope;
2. captures the immutable task baseline and attempt snapshot before the first write;
3. verifies the caller-provided pre-edit SHA-256, rejects byte no-ops, and invokes semantic
   `write_text` only for plan-authorized BSL paths;
4. records the normalized tool outcome in the in-progress `AttemptRecord` before any later semantic
   operation, then reads the workspace back and requires the exact requested bytes;
5. records pre/post SHA-256 evidence plus bounded workspace diff/stat evidence and rejects any
   changed or tool-reported resource outside the plan scope;
6. invokes one semantic partial `load_changes` for the single owning metadata object and records its
   outcome before continuing;
7. runs one required semantic `check_configuration` and records its authoritative native result;
8. finishes the attempt and transitions the task to `verifying`, never `completed`.

`TaskState.record_attempt_progress()` makes in-progress tool outcomes/diff references serializable
without finishing the attempt. The existing TaskState codec needs no schema change.

## Failure and rollback policy

Failures before a known infobase mutation restore the attempt workspace snapshot when restoration
is safe. A load failure that explicitly reports `NOT_MUTATED` also permits source rollback. Once a
load may have mutated the infobase, source is preserved so diagnostics and diff remain aligned with
the attempted state.

An unknown mutating result is recorded as unknown state, stops later operations, and blocks the
task at the safety boundary. It is never replayed or rolled back as though the infobase state were
known. Unauthorized workspace/tool-reported mutations also block at the safety boundary.

Designer success is not task completion. Acceptance evidence and final completion remain the
responsibility of the verifier in #27.

## Real 1C gate

The integration test uses a disposable fresh file infobase and the repository fixture. It dumps one
CommonModule, applies the executor edit through the workspace, performs the targeted MCP partial
load, runs the official CLI Designer configuration check, and then re-dumps the same object from the
infobase to prove the marker was actually loaded. The test asserts that `UpdateDBCfg` is never
called for this code-only attempt.
