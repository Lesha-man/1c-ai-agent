# Planner boundary

The planner converts a `TaskState` goal plus bounded discovery evidence into an editable, executable plan. It is intentionally separated from execution: planning may inspect code, but it must not mutate workspace files, configuration XML, an infobase, or Enterprise state.

## Inputs and output

The public entry point is `agent.planner.Planner`. It receives the repository-owned `ModelGateway`, `OneCTools`, current `TaskState`, and the `DiscoveryBundle` from the discovery stage.

The model receives a strict JSON schema. Schema validation is only the first gate. Before a plan is installed, the planner also validates task identity, deterministic revision ID, resource provenance, runtime semantic capabilities, dependency ordering, scope classification, verification coverage, and bounded sizes.

Plan revision IDs are deterministic and unique: `plan-<task-hash>-r<N>`. The expected value is supplied in the task-state model context and independently recomputed server-side.

## Read-only model tools

The runtime capability manifest may contain mutating capabilities needed by a future execution stage, but the planner exposes only these model tools:

- `search_code`
- `read_text`

The dispatcher checks the same allowlist again before invoking `OneCTools`. Native provider names, MCP method names, and mutating semantic tools are therefore not planner capabilities. An undeclared/native/mutating model call is rejected before any mutation method can run.

Follow-up discovery is bounded by model-turn, tool-call, and evidence-character budgets. Duplicate calls are rejected. Search/read failures are returned as evidence to the model; cancellation stops planning. Missing or ambiguous objects are not guessed.

## Evidence and scope

Every mutating resource must cite evidence that resolves to the same source path or configuration target, or point at an explicit read-only discovery step. Initial `DiscoveryBundle` snippet IDs and bounded follow-up evidence IDs are the only accepted planner provenance IDs.

A whole-configuration target or similarly broad scope requires an explicit evidence-based justification. Unknown mutating resources require an explicit discovery step. Steps may depend only on earlier steps, which prevents cycles and makes execution order deterministic.

Discovery provenance remains part of the full `Plan`. `TaskState.PlanRevision.evidence_ids` contains only IDs already registered in durable `TaskState.evidence`; the planner does not silently import transient discovery evidence into persistent task evidence.

## Change and verification classes

The semantic validator distinguishes:

- `code-only`: source `.bsl` edits; expected mutation is `source-edit`;
- `metadata`: configuration metadata/XML targets;
- `form`: form targets;
- `mixed`: more than one known class;
- `unknown`: allowed only when the mutating resource has an explicit discovery step.

Metadata/form changes require Designer verification. Form and mixed changes require Enterprise verification. Behavioral code goals also require Enterprise verification. Every acceptance criterion must be observable, use an executable repository verification kind, and have a matching verification step. Implementation tautologies such as “file changed” or “load returned success” are rejected.

## Task-state outcomes

A validated plan installs acceptance criteria, appends one `PlanRevision`, and transitions `PLANNING -> EXECUTING`. Model decisions that need clarification transition to `NEEDS_HUMAN`; unavailable semantic capabilities transition to `UNSUPPORTED`; schema, safety, or semantic validation failures transition to `BLOCKED` with a safety-boundary blocker.

Replanning preserves existing acceptance-criterion IDs, increments criterion revisions, and produces the deterministic next plan revision ID.
