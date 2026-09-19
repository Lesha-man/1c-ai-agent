# SaaS control plane ↔ customer 1C worker protocol

Status: architecture contract for Issue #218.

The commercial product runs autonomous agent orchestration and model-provider access in the SaaS
control plane while all privileged 1C/platform activity runs beside the customer's explicitly
registered DEV/TEST environment. This document defines the **transport-independent semantic
protocol** between those authorities.

The initial contract version is **protocol version 1**. It is a repository-owned product contract,
not a WebSocket/SSE/gRPC API and not a generic remote-execution protocol.

## Non-negotiable boundary

```text
browser
   |
   v
SaaS control plane
(task state + agent orchestration + model gateway + approvals)
   |
   | protocol v1 semantic messages over authenticated outbound TLS transport
   v
customer 1C worker
(local identities/credentials + OneCTools adapters + workspace/disposable TEST + #98 Apply)
   |
   v
registered DEV/TEST 1C infobase
```

The control plane owns user/tenant/task intent and autonomous reasoning. The worker owns every local
1C credential, platform process, native command, local path, mutable workspace, disposable TEST and
destination mutation.

The worker protocol has **no** operation for:

- a generic shell or PowerShell command;
- arbitrary filesystem read/write/list by local path;
- raw SQL or DBMS access;
- arbitrary BSL/query-console execution outside an explicitly repository-owned semantic capability;
- unrestricted native 1C command/method dispatch;
- remote desktop/session control;
- reading raw environment variables, credential stores or local API keys.

The model/planner can request only repository-owned semantic capabilities admitted by the worker.
Concrete Designer switches, MCP tool names, provider SDK calls and local executable paths are built
inside local adapters and never become cloud/model-controlled fields.

## Existing contracts are authoritative

Protocol v1 transports existing repository semantics rather than inventing a second tool model:

- `tools.onec.OneCTools`, `CapabilityManifest`, `OperationControls`, `OperationResult`,
  `OperationFailure`, `Retryability` and `MutationState`;
- `ToolBackendIdentity`/backend-selection provenance;
- durable task/run/attempt/evidence identity from `agent.state`;
- selected DEV/TEST intake identity from #97;
- exact verified candidate and `DeliveryApproval`/delivery state from #98.

The cloud-side implementation in #219 should therefore be an adapter over the existing agent-facing
contracts. The worker implementation in #205 should dispatch validated semantic requests to local
repository-owned adapters. Neither side may fork planner/orchestrator semantics into a separate
"SaaS agent".

## Protocol/version compatibility

Every semantic message carries `protocol_version=1` and a fixed `message_kind`. Version support is
negotiated before a task is leased to a worker.

Protocol v1 message kinds are:

- `capability_advertisement`;
- `worker_heartbeat`;
- `operation_request`;
- `operation_progress`;
- `operation_result`;
- `cancel_operation`;
- `reconcile_operation`;
- `apply_request`;
- `apply_result`.

An unsupported protocol version, unknown message kind, malformed required field, unknown semantic
capability or incompatible capability surface fails closed before native execution. There is no
automatic downgrade to a weaker protocol or broader local primitive.

A future compatible extension must be explicitly advertised. Required semantic changes use a new
protocol version; a transport implementation must not infer compatibility merely because its JSON
parser accepts extra fields.

Worker software revision, 1C platform identity and capability-manifest fingerprints are separate
from `protocol_version`. A transport reconnect does not silently bless a changed capability surface.

## Identities

All cloud-visible identities are bounded opaque identifiers or hashes. They are not credentials and
must not encode local secrets or unrestricted paths.

A leased operation is bound to:

| Identity | Meaning |
| --- | --- |
| `tenant_id` | SaaS tenant/organization that owns every referenced object |
| `worker_id` | enrolled worker bound server-side to exactly one tenant |
| `lease_id` | current worker connection/lease generation; stale generations are rejected |
| `registered_base_id` | opaque cloud identity for one worker-local DEV/TEST registration |
| `task_id` | durable user task identity |
| `run_id` | one durable execution/resume generation for that task |
| `operation_id` | one semantic operation identity |
| `idempotency_key` | deduplication identity for one exact semantic request |
| `request_fingerprint` | SHA-256 of the canonical semantic request and its bindings |

Authentication credentials/tokens are transport concerns and must not appear in task, operation,
model, evidence or artifact payloads. `worker_id` and `lease_id` are correlation identities, not
proof of authentication by themselves.

Every server-side task/event/artifact/approval reference is tenant-scoped. A worker/base/task
combination that does not belong to one tenant is rejected before execution.

## Outbound connectivity and enrollment

The worker initiates the production connection to the SaaS over TLS; a customer network should not
need an inbound public port for normal operation. The transport authenticates the SaaS endpoint and
the enrolled worker.

#220 owns the concrete user authentication, worker bootstrap credential, rotation/revocation and
cryptographic choices. Protocol v1 requires only these invariants:

- worker authentication is non-human, tenant-bound, scoped, rotatable and revocable;
- a revoked/stale worker cannot obtain a new valid lease or start a mutation;
- one worker credential cannot authorize another tenant/worker/base;
- transport credentials never enter semantic messages or model context;
- reconnect creates/refreshes a lease generation and stale-lease messages are ignored/rejected.

WebSocket, SSE, long polling, HTTP streaming, gRPC or another suitable transport may implement the
connection. No transport-specific frame or method name is part of the agent-facing contract.

### Lease heartbeat

A `worker_heartbeat` is bound only to the authenticated `tenant_id`, `worker_id` and current
`lease_id`, with a monotonic lease-local sequence/timestamp and bounded sanitized health/capacity
facts if needed for routing. It does not carry source, credentials, native process output or task
success.

Missing heartbeats may expire the cloud lease and stop new dispatch, but expiry never proves an
in-flight operation stopped. In particular it never releases an ambiguous mutation slot; reconnect
must reconcile durable operation state first.

## Capability advertisement

Before task routing, a worker emits a bounded `capability_advertisement` containing:

- protocol version(s) it supports;
- `tenant_id` and `worker_id`;
- non-secret worker software revision;
- sanitized supported 1C platform identity/revision where known;
- repository-owned semantic `CapabilityManifest`;
- bounded `ToolBackendIdentity`/selection provenance or an equivalent deterministic fingerprint;
- negotiated hard limits for request, result, diagnostic, progress and artifact sizes;
- an `advertisement_fingerprint` over the normalized advertised surface.

The advertisement contains no connection string, username/password, local executable path or raw
provider configuration.

Each operation request binds the advertisement fingerprint it was planned against. If the worker's
semantic capability surface changes before execution, it rejects the stale request and the cloud
re-plans/reconciles explicitly. It does not silently select a broader/weaker backend after execution
starts.

## Semantic operation request

An `operation_request` carries only the data needed to invoke one existing semantic capability:

```text
protocol_version = 1
message_kind = operation_request

tenant_id
worker_id
lease_id
registered_base_id        # when the operation is base-bound
task_id
run_id
operation_id
idempotency_key
advertisement_fingerprint

capability                # repository CapabilityName
semantic_request          # validated capability-specific repository data
scope                     # repository semantic scope, never a local absolute path
deadline_utc              # bounded absolute deadline
bindings:
    input_fingerprint?    # exact source/input identity where applicable
    baseline_fingerprint? # selected-base/workspace baseline where applicable
    candidate_fingerprint?# exact candidate where applicable
    evidence_fingerprint? # exact prior review/verification/evidence set where applicable

request_fingerprint
```

Protocol v1 computes the fingerprint from the canonical semantic request fields:
`protocol_version`, `message_kind`, tenant/worker/base/task/run/operation identities,
`idempotency_key`, `advertisement_fingerprint`, capability, semantic request, scope, effective
deadline and input/baseline/candidate/evidence bindings. The `request_fingerprint` field itself is omitted
from its own input.

`lease_id` is deliberately **not** part of the request fingerprint: reconnect creates a new lease
generation, while redelivery of the same logical operation must retain the same idempotency key and
request fingerprint. The current lease is validated independently on every delivered message.
Transport headers, credentials, retry counters and connection timestamps are also excluded.

Canonicalization must use one repository-owned deterministic JSON convention on both sides (UTF-8,
normalized repository enum/path/hash values, sorted object keys and no insignificant whitespace).
#205/#219 must share that helper rather than independently inventing fingerprint rules. Reusing an
idempotency key with a different request fingerprint is a protocol error.

The worker validates tenant/worker/base binding, lease, protocol version, capability advertisement,
deadline, request schema, semantic inputs, limits and fingerprints **before** native execution.

`OperationControls` semantics remain authoritative. An absolute deadline is transferred; the worker
may enforce a stricter local maximum but must never silently extend the cloud deadline into an
unbounded operation.

## Result envelope

An `operation_result` echoes the exact operation/request/advertisement identities and carries a
faithful bounded serialization of the repository `OperationResult` semantics plus an explicit
remote mutation fact:

```text
operation_id
idempotency_key
request_fingerprint
advertisement_fingerprint

operation                 # repository CapabilityName; must match the request capability
status
scope                     # worker-reported repository OperationScope
mutation_state            # NOT_MUTATED | MUTATED | UNKNOWN
retryability?             # non-success only, from OperationFailure
typed semantic value?     # only when allowed by the capability contract
affected_resources        # exact worker-reported tuple[ResourceRef, ...]
bounded diagnostics
bounded evidence metadata
backend provenance
duration
failure?                  # normalized repository failure
result_fingerprint
```

Remote mutation state is conservative and deterministic:

- read-only capabilities always report `NOT_MUTATED`;
- a non-success result uses the existing repository `OperationFailure.mutation_state`;
- `UNKNOWN` status therefore necessarily carries `UNKNOWN` mutation state and requires
  reconciliation;
- a successful capability whose intrinsic effect includes workspace or infobase mutation reports
  `MUTATED` conservatively, even when a particular native operation may have been a no-op.

`retryability` is present only for non-success results and is copied from the repository failure
contract. Remote status/failure/mutation fields must agree with `ONETOOLS_CONTRACT.md`; transport
code cannot reinterpret a repository `UNKNOWN` as `FAILED` or `TIMEOUT`.

`operation`, `scope` and `affected_resources` are worker-reported semantic result fields, not
values reconstructed from the request. The cloud adapter verifies `operation` against the requested
capability and applies the same repository scope-safety checks used locally. For a successful
mutation (and for a failure that proves mutation occurred), the worker must report the exact affected
semantic resources required by the existing capability/executor contract; missing or extra resources
block the result. The cloud must never fill an empty `affected_resources` tuple from requested scope,
because that would hide an out-of-scope or incompletely attested mutation.

`result_fingerprint` is SHA-256 over the same protocol-v1 canonical JSON convention applied to
the stable semantic result identity: operation/idempotency/request/advertisement fingerprints,
repository operation/scope, status, mutation state, typed value when allowed, affected resources,
normalized failure/retryability, bounded diagnostics/evidence metadata, backend provenance and
duration. It excludes `lease_id`, delivery
timestamp, transport headers and progress events, so the same durable terminal result can be
re-presented after reconnect without changing identity.

A successful process exit, delivered network response, uploaded file or progress event is not
authoritative success unless the semantic capability's normal repository evidence contract is
satisfied.

## Progress events

`operation_progress` is bounded observability, not evidence of success. Each event is bound to the
tenant/task/run/operation/lease and has a monotonically increasing operation-local sequence number,
timestamp, bounded phase identifier and bounded sanitized summary.

Progress must not contain secrets, unrestricted source, native command lines or raw environment
data. Missing/out-of-order progress can affect UI freshness but never changes authoritative
operation state.

A worker may durably record internal execution phases such as "accepted", "native execution
started", "mutation may have started" and "terminal result persisted". The local journal, not the
successful delivery of a progress frame, is authoritative for reconciliation after disconnect.

## Idempotency and duplicate delivery

Idempotency prevents duplicate execution; it is not permission to replay ambiguity.

For one tenant/worker/task/run:

1. the same `idempotency_key` + same `request_fingerprint` identifies the same semantic request;
2. if a durable terminal result exists, duplicate delivery returns that same result identity rather
   than executing again;
3. if the operation is still active, duplicate delivery observes the same operation and does not
   start another native process;
4. the same key with a different request fingerprint is rejected;
5. a mutating operation in `UNKNOWN` is never re-executed under a new key merely to "try again";
   it must be reconciled first.

The worker keeps enough durable local operation intent/result information to distinguish
never-started, known-not-mutated, known-mutated and ambiguous execution after process or network
restart. #205 owns the storage implementation; #219 owns the durable cloud counterpart.

## Lease and mutation serialization

A lease is an authority/connectivity generation, not permission to create parallel mutations.
Protocol v1 uses a conservative **single mutating-operation slot per worker**: one task/run owns that
slot while an operation whose intrinsic capability effect includes workspace or infobase mutation
is active or ambiguous. This prevents two tasks from racing shared 1C processes, registrations,
workspaces or the same registered base. The safe default is also to serialize read-only operations
against an active mutation unless a repository-owned capability policy explicitly proves the
concurrency safe.

A later protocol/policy revision may narrow the slot to proven-disjoint run/base resources only
after containment and process ownership make that safe; neither #205 nor #219 may infer such
parallelism independently.

Lease expiry/disconnect does **not** release that mutation slot merely because the cloud stopped
hearing heartbeats. A replacement lease must first use the durable operation journal/reconciliation
path to prove the previous mutation terminal or `NOT_MUTATED`. This prevents reconnect from
turning one ambiguous mutation into two concurrent native operations.

A delayed response/progress frame from a stale lease cannot satisfy a different/newer
operation/request/candidate. If the old operation has a durable terminal result, the worker
re-presents that same result identity through the current lease/reconciliation path rather than
treating the stale frame itself as authoritative.

## Disconnect, timeout, cancellation and reconciliation

A heartbeat/lease reports connectivity only. It never proves task or tool success.

When connectivity is lost:

- if the worker can authoritatively prove the request never entered semantic execution, the outcome
  remains `NOT_MUTATED`;
- a read-only operation remains non-mutating and may become a typed transport/tool failure according
  to normal retry policy;
- a mutating operation with an authoritative local terminal result returns that result after
  reconnect;
- if mutation may have started and no authoritative terminal/post-state result exists, the cloud
  records `UNKNOWN` and blocks blind retry.

`cancel_operation` targets the exact tenant/task/run/operation identity and is idempotent. A
cancellation acknowledged before execution/mutation can remain `NOT_MUTATED`; once mutation may
have started, cancellation without authoritative final state cannot be represented as safely
cancelled/not-mutated.

`reconcile_operation` is the only path out of an ambiguous mutating remote attempt. The worker
compares its durable journal and current local authoritative state with the original request,
baseline/candidate fingerprints and operation evidence. It returns one of:

- proven `NOT_MUTATED`;
- proven `MUTATED` with the required semantic/post-state evidence;
- still `UNKNOWN`.

If the result remains `UNKNOWN`, the task stays blocked/manual-recovery or uses the repository's
existing environment-recreation policy where that policy is explicitly valid. The control plane
must not manufacture success or submit a fresh mutation against unreconciled state.

## Apply is a separate high-integrity semantic request

Apply is not generic tool execution. An `apply_request` references the existing #98
`DeliveryApproval` semantics and binds at least:

- tenant, worker and exact registered destination;
- exact task;
- exact verified candidate identity/fingerprint;
- approval identity;
- expected destination/baseline fingerprint;
- exact source/candidate/evidence fingerprints required by the persisted delivery candidate.

The Apply authority is not created by model/browser-supplied fields. The request is accepted only on
the authenticated current worker channel under the tenant/user approval policy owned by #220. That
security layer binds the approval to the authorized user/tenant/worker/base and enforces replay,
expiry/one-use policy as applicable; the semantic payload then reuses #98's exact
`DeliveryApproval` candidate/destination/baseline binding. Worker authentication does not replace
user authorization, and user authorization does not replace local candidate/drift verification.

The cloud never supplies a raw destination connection string, credential or arbitrary local source
path. The worker resolves the opaque registered base locally, verifies that the approval matches the
persisted exact candidate, then **recaptures/revalidates destination drift immediately before
mutation** using #98. A valid cloud approval cannot override a local drift mismatch.

Apply uses the same idempotency/UNKNOWN rules as any mutation, plus #98's stronger rule that an
unfinished attempt reservation is non-replayable until destination reconciliation. `apply_result`
carries the bounded existing delivery outcome/mutation/evidence identities; it does not reinterpret
partial/unknown delivery as success.

## Artifacts and customer-data boundary

Configuration source, diffs, diagnostics, screenshots and evidence are customer data. Source may
leave the worker when task execution/model context requires it; the product must not claim to be
source-blind.

Cloud/model transfer is allowed only when all of these are true:

- the data is needed for the current authorized task/capability;
- it is bounded by negotiated limits;
- it is tenant/task/operation scoped;
- local secrets and unrelated business data are removed;
- its retention/deletion policy is known before persistence;
- ordinary application logs/metrics/traces do not copy raw source or secrets.

Cloud-visible artifact metadata includes an opaque artifact ID, semantic/evidence kind, SHA-256,
byte count, media type, tenant/task/operation binding, data classification and retention/expiry
metadata. The worker rejects an artifact whose declared size/hash/binding does not match the
transfer. Large artifacts are transferred separately from progress/result summaries; URLs/object
storage details are transport/storage implementation concerns.

Normal semantic messages never contain:

- 1C/database usernames or passwords;
- DBMS credentials or connection strings;
- worker enrollment/authentication secrets;
- model-provider API keys;
- raw environment variables;
- arbitrary local customer files;
- unrestricted full filesystem paths;
- unrelated business records;
- hidden native command lines/tool payloads.

Portable repository `SourcePath` values and opaque registered-base/artifact identities cross the
boundary instead of local absolute paths.

## Model-provider boundary

Commercial model calls run in the SaaS control plane. Provider credentials are server secrets and
are never sent to the worker. Selected bounded customer source/evidence may be included in a model
request only under the task's tenant/data policy.

The worker does not host autonomous planning, does not receive hidden reasoning and does not need
provider credentials. A worker response is semantic evidence/input to the existing cloud agent
loop, not a request to run another model locally.

## Local development compatibility

The local CLI/runtime remains a supported developer and integration harness. It may compose the
agent directly with local `OneCTools` implementations without serializing protocol v1, but it must
preserve the same semantic capability, mutation, verification, retry/reconciliation and #98 Apply
invariants.

Tests for local behavior remain authoritative and must not be weakened merely because the commercial
composition is remote.

## Downstream ownership

This contract intentionally leaves implementation choices to the follow-up Issues while freezing
their shared boundary:

- **#205** implements the customer worker, local registration, durable operation journal and local
  semantic dispatcher.
- **#219** implements the SaaS task runtime, cloud durable state and remote `OneCTools` adapter.
- **#220** implements tenant/user authorization, worker enrollment/revocation, concrete
  authentication, privacy/retention and audit controls.
- **#221** implements the browser UI against the SaaS API only.
- **#222** packages/installs/updates the already-constrained worker.
- **#223** adds commercial metering/quotas/subscriptions without changing task correctness.
- **#225** deploys/operates the control plane.
- **#224** proves the end-to-end browser -> SaaS agent -> worker -> 1C technical release gate.

Those Issues may choose concrete transport/storage/framework technology, but they must not redefine
the semantic authority split, credential boundary, idempotency/UNKNOWN behavior, Apply binding or
generic-execution prohibition established here.
