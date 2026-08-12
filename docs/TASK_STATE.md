# Durable task state

Issue #16 defines the product agent's durable source of truth for task lifecycle, plans, attempts, evidence, acceptance criteria, blockers, and terminal outcomes. It is deliberately independent of any model provider, MCP transport, 1C adapter, persistence database, or planner strategy.

## Versioned persistence

`agent.state.TaskState` uses `TASK_STATE_SCHEMA_VERSION = 1`. `to_dict()` / `to_json()` emit a deterministic representation, and `from_dict()` / `from_json()` validate the complete persisted shape before returning a state object.

Unknown schema versions, unknown fields, invalid enum values, malformed timestamps, broken evidence references, non-contiguous plan/attempt numbering, and other invariant violations fail with `TaskStateError`. The runtime must not silently reinterpret a newer or malformed task record.

The task goal and historical records are immutable values. Updates create a replacement `TaskState`; attempts, plans, evidence, and criteria are frozen records. This keeps failed attempts available after later retries succeed and avoids rewriting why earlier work failed.

## Lifecycle

The state model distinguishes:

- `created`, `discovering`, `planning`, `executing`, `verifying`, and `retrying` active phases;
- `blocked` and `needs-human` paused outcomes that may resume after their blocker is resolved;
- `completed`, `failed`, `cancelled`, and `unsupported` terminal outcomes.

Transitions are validated explicitly. Starting an attempt is allowed only while `executing`, only one attempt may be in progress, attempts are numbered contiguously, and `max_attempts` bounds the recorded attempt history without defining retry strategy.

Blocking states carry a typed `Blocker` such as unsupported capability, missing prerequisite, ambiguous requirement, external dependency, repeated failure, or safety boundary. Ordinary implementation failure remains distinct from blocked, unsupported, or needs-human outcomes.

## Acceptance criteria and evidence

Acceptance criteria are versioned by stable criterion ID and revision. A criterion records its requirement, verification kind, required/optional status, current result, and the evidence IDs supporting that result.

Implementation evidence and acceptance evidence are intentionally different:

- implementation evidence can prove that an edit, load, or other execution step occurred;
- acceptance evidence can prove an observable criterion outcome;
- only matching **authoritative acceptance evidence** can make a criterion `passed`.

A successful tool/load operation therefore cannot be used as a substitute for behavioral or other authoritative verification.

`completed` is valid only when every required criterion is `passed`, no attempt is still in progress, and no recorded tool outcome has unresolved `MutationState.UNKNOWN`. Optional criteria may remain unknown without blocking completion.

## Attempts and plans

`PlanRevision` stores an ordered immutable revision number, stable plan ID, timestamp, concise summary, and evidence provenance. The model does not own planner strategy or prompts; later planner work may attach its structured plan artifact through evidence references.

`AttemptRecord` stores:

- ordered attempt number and stable attempt ID;
- plan revision used by the attempt;
- start/finish timestamps and terminal attempt status;
- intended and actually changed resources;
- normalized tool outcomes and their mutation states;
- diff evidence references;
- per-criterion verification results;
- concise failure diagnosis.

Tool outcomes distinguish known success/failure from cancellation and unknown execution/mutation state. The state model records those facts but does not decide whether or how to retry them.

## Reasoning/data boundary

Canonical task state contains structured decisions, evidence references, concise summaries, and diagnostics needed for resume/verification. It does not require or persist hidden chain-of-thought, raw provider transcripts, provider SDK objects, native MCP command names, credentials, or unbounded logs. Large/native evidence should live in bounded artifacts referenced by stable IDs.

## Verification

Unit tests cover lifecycle transition invariants, completion gating, implementation-vs-acceptance evidence, evidence provenance, blocker outcomes, immutable failed-attempt history, attempt budgets/order, interrupted in-progress resume state, unknown mutation state, deterministic serialization round trips, and strict rejection of malformed/unknown persisted schemas.

Issue #16 is a pure product-state model and does not claim real 1C behavior, so no real-1C gate is required for this change.
