# Adaptive 1C knowledge context

This document defines the repository-owned knowledge assembly contract used by planning, authoring,
source-corrective repair and adversarial final review.

The invariant is **one 1C knowledge system, many model adapters**. Domain evidence selection is
driven by task/stage/work-unit facts and hard context limits. Provider or model names do not change
1C retrieval, ranking, source authority or `top_k`.

## Evidence sources and authority

Knowledge sources are intentionally not interchangeable:

| Kind | Establishes | Does not establish |
| --- | --- | --- |
| project discovery/source/metadata | what exists, scoped resource identity and mutation targets | official platform semantics or normative standards |
| exact-version official documentation | current 1C platform/API semantics for the pinned platform version | mutation authority or project-local style |
| official `v8std` | current official development standards/methodology and applicability | source existence, target authorization or runtime proof |
| project-local authoring references | analogous implementation/style in the current codebase | normative correctness or target authorization |
| compact upstream work-unit summaries | durable dependency facts/evidence IDs needed by downstream work | full repeated source/history or fresh target authorization |

Official text and project examples are read-only context. They never add `ResourceRef` authority,
expand `OneCTools` capability scope or replace independent verification.

## Common selection contract

`agent.knowledge_context` owns typed `KnowledgeEvidence`, `KnowledgeBudget`,
`KnowledgeSelection` and telemetry contracts. Selection is deterministic for the same evidence and
budget and considers:

- required vs optional evidence;
- retrieval/relevance score;
- source kind and stable provenance;
- title/section/standard-ID relevance for standards;
- duplicate evidence IDs/content hashes and already-visible evidence;
- marginal value of weaker same-kind evidence;
- count, character, per-item and token-estimate ceilings.

Source-specific retrieval caps are subordinate to the final request budget. In authoring/repair,
project references, exact-version documentation and `v8std` compete for the remaining
`ModelRequest.budget`; the wrapper never increases that hard budget to make evidence fit.

## Stage behavior

### Planning

Before the first paid planning turn, the planner performs deterministic source prefetch and, when a
standards provider is configured, a small bounded `v8std` search derived from the task and discovery
surface. Accepted snippets become typed follow-up evidence and durable evidence identities.

If baseline evidence is insufficient, the existing structured planner output may request one bounded
read-only documentation or standards lookup. Direct reads require an already accepted locator or
`v8std` evidence ID. Equivalent repeated requests are rejected rather than browsed indefinitely.

### Authoring

Initial authoring reuses `AuthoringReferenceProvider` for project-local examples and automatically
retrieves bounded official standards. Exact-version documentation is also retrieved when
deterministic platform-semantic signals are present (for example managed-form/client-server,
query/register, transaction/locking, file/external-resource or security semantics).

All selected knowledge remains inside the original model request budget.

### Source-corrective repair

Repair derives retrieval terms again from the current failure diagnostics and current authorized
source paths instead of replaying initial-authoring context. Project references and `v8std` are
reselected under the repair budget. Existing repair documentation remains in the same immutable
model-request budget, so additional knowledge cannot grow the request without bound.

### Adversarial review

Final review performs a bounded standards search from the current cumulative candidate: goal,
changed resources and current diff evidence. Accepted standards evidence is inserted into the
candidate before fingerprinting/model review. A changed candidate therefore obtains a new
candidate-bound evidence/fingerprint rather than reusing stale review context.

## Work-unit / large-feature context

`agent.knowledge_work_units` is the #196/#198-facing composition seam. It does not implement their
orchestration or dependency graph.

A work unit receives:

```text
immutable feature goal + compact feature-plan summary
    + current work-unit goal/dependencies
    + current scoped project/knowledge candidates
    + compact summaries/evidence IDs from dependency/shared upstream units
```

Dependency summaries are required evidence. If the hard work-unit budget cannot fit a mandatory
dependency fact, `KnowledgeSelection.required_omitted` makes the omission explicit; callers must
block/reconcile/follow up rather than silently proceeding. Unrelated completed units are not copied
into every downstream prompt.

## Telemetry

`KnowledgeTelemetry` records bounded tuning/benchmark data only:

- stage and automatic vs model-requested lookup;
- searched/selected counts by knowledge kind;
- selected character/token estimates;
- truncation and required-omission events;
- cache-hit flag where known;
- selected and materially cited evidence IDs;
- work-unit participation.

High-level reports do not duplicate raw source/docs/standards snippets. The local runtime publishes
this aggregate as `knowledge_context`.

## Failure semantics

The shipped CLI composes the provider from the shared local cache at
`<task_root>/knowledge/v8std.sqlite`; the cache is populated only by the separate explicit sync
operation and is never committed or copied into task reports.

Missing, stale or unavailable knowledge is never replaced by model memory pretending to be official
evidence. Automatic optional baseline retrieval may truthfully degrade to the remaining accepted
sources; a model-requested required lookup that cannot be satisfied becomes a blocked external
dependency.

Retrieved knowledge is guidance/evidence only. Designer/Enterprise/runtime verification and the
current repository mutation/acceptance contracts remain authoritative for task completion.
