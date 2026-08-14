# Planner boundary

The planner converts a `TaskState` goal plus bounded discovery evidence into a small,
validated change plan. Planning is intentionally separated from execution: it may
perform bounded source search/read operations, but it never writes source, loads a
configuration, updates a database configuration, or runs Enterprise acceptance.

## Public seam

`agent.planner.Planner` depends only on repository-owned contracts:

- `tools.model.ModelGateway`;
- `tools.onec.OneCTools`;
- `agent.state.TaskState`;
- `agent.discovery.DiscoveryBundle`.

Provider SDK responses, native MCP method names, executable paths, and
`cc-1c-skills` command names do not enter the planner contract.

The model receives a strict JSON output schema. Schema validation is only the first
gate. The repository then validates task identity, schema version, deterministic
revision ID, exact resource provenance, semantic capability availability, ordered
steps, minimal scope, mutation class, verification coverage, and acceptance
criteria before a plan can enter task state.

Plan revision IDs are deterministic and unique:
`plan-<task-hash>-r<N>`. The expected value is supplied in task-state context and
independently recomputed before accepting model output.

## Read-only follow-up discovery

The runtime capability manifest can contain future execution capabilities such as
`write_text` and `load_changes`, but the planner exposes only:

- `search_code`;
- `read_text`.

The dispatcher enforces the same allowlist again before calling `OneCTools`.
Unknown/native/mutating model calls therefore fail before any mutation method can
run.

Follow-up discovery is bounded by model-turn, tool-call, and evidence-character
budgets. Duplicate calls are rejected. Search/read failures remain diagnostic
context, but only successful reads and concrete search matches contribute resource
references that can authorize a later plan.

## Evidence and scope

Every mutating resource must either cite discovery/follow-up evidence linked to
that exact source path/configuration target or name an earlier explicit read-only
discovery step that explicitly names that resource. A relevant snippet or unrelated
discovery step is not automatically mutation authorization for another resource.

Whole-configuration or similarly broad changes require explicit justification.
Unknown resource classes require explicit discovery. Step dependencies may refer
only to earlier steps, preventing circular plans.

The full `Plan` retains transient discovery provenance. A durable
`TaskState.PlanRevision` references only evidence IDs already registered in
`TaskState.evidence`; planning never invents durable evidence records merely to
satisfy state serialization.

## Acceptance and verification invariants

Acceptance criteria describe observable outcomes and every planned verification
step binds to criteria of the same verification kind. This prevents a decorative
Enterprise or Designer step from satisfying a plan while durable completion relies
on weaker source-only evidence.

Executable platform verification also names its repository-owned capability:
Designer uses `check_configuration`, Enterprise uses `run_test`, and database
verification uses `update_database`. If source is edited before a platform check,
the plan must contain a later `load_changes` implementation step so verification
cannot run against an unchanged infobase.

The planner checks each implementation step's declared `mutates` flag against the
runtime capability manifest instead of trusting the model's flag or duplicating a
second mutation-effect mapping. Tautologies such as "file changed" or "load
returned success" are rejected as acceptance criteria, and persisted criterion text
is also scanned for native provider/MCP names.

## Task-state outcomes

A valid plan installs/revises acceptance criteria, appends one `PlanRevision`, and
moves `PLANNING -> EXECUTING`. Ambiguous requests become `NEEDS_HUMAN`; plans that
require unavailable semantic capabilities become `UNSUPPORTED`; malformed,
over-broad, provenance-invalid, or otherwise unsafe output becomes `BLOCKED`.
Normalized model failures remain attached to the planning result so their kind and
retryability are not lost; model or follow-up cancellation transitions the task to
`CANCELLED`.

This Issue owns initial planning and clarification before execution. Once a task has
an attempt record, the planner refuses to re-enter planning; failure diagnosis,
unknown-mutation reconciliation, corrective context, and retry policy belong to
#27. This fail-closed boundary prevents blind replay without partially implementing
the downstream retry loop here.

Pre-execution replanning preserves criterion IDs and required/optional status,
increments criterion revisions, and uses the deterministic next plan revision ID.
A `DiscoveryBundle` must also match the current task goal and schema before any
model turn can consume it.
