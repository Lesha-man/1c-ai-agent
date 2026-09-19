# OneCTools contract

`tools.onec.OneCTools` is the stable semantic boundary between the product-agent layer and concrete 1C/open-source integrations.

The agent may reason about operations such as `dump_objects`, `load_changes`, `check_configuration`, and `run_test`. It must not know `1C_mcp` server/tool names, Designer command-line switches, provider SDK response objects, local executable paths, or transport JSON.

## Backend selection

A concrete runtime composes `OneCTools` implementations as capability backends. Each backend has a bounded, non-secret identity (backend ID, provider, revision, implementation and trust classification) plus a digest of its normalized `CapabilityManifest`. `ProductOneCTools.backend_selection()` records the exact owner chosen for every available semantic capability.

Selection happens before execution. When more than one implementation advertises the same semantic capability, an explicit `BackendSelectionPolicy` chooses by stable backend ID and admitted trust level. Missing, unavailable, disallowed or ambiguous candidates fail closed; an execution failure never triggers an implicit switch to a weaker backend. The selected manifest is included in runtime identity, so resume rejects behavior-significant provider, revision or capability-surface drift.

Enterprise acceptance is the first multi-provider plug point: the existing web implementation remains valid while another implementation can be selected for the same `RUN_TEST` semantics. Project-owned test frameworks can add their semantic capability below this seam without introducing framework-native commands into planner or orchestrator code. Regardless of backend, workspace containment, disposable-TEST mutation policy, normalized results and repository-owned verification remain authoritative.

## Remote SaaS composition

The SaaS composition does not replace this contract with a transport API. The cloud-side remote
adapter presents the same semantic `OneCTools` surface to the agent core and serializes only the
repository-owned intent needed by the enrolled customer worker. The worker advertises a bounded
semantic capability surface and executes it through its admitted local integrations.

[`REMOTE_WORKER_PROTOCOL.md`](REMOTE_WORKER_PROTOCOL.md) defines the versioned remote envelope.
It must preserve `CapabilityManifest`/backend provenance, `OperationControls`, typed
`OperationResult`, evidence fingerprints, retryability and mutation ambiguity. A network timeout
after a mutating operation may have started is therefore **not** automatically a safely retryable
`TIMEOUT`; absent authoritative terminal evidence it becomes `UNKNOWN` and requires
reconciliation. The remote layer never exposes `call_tool(name, json)`, shell commands, native
method names, local filesystem paths or provider SDK payloads to the model/planner.

## Operation model

Every operation returns a typed `OperationResult[T]` with:

- semantic `CapabilityName`;
- `OperationStatus`;
- finite non-negative measured duration;
- explicit partial/full `OperationScope`;
- typed value where the operation has one;
- affected semantic resources;
- bounded diagnostics;
- produced evidence/artifact references;
- one normalized `OperationFailure` for every non-success result.

A successful native process exit alone is not sufficient evidence. Adapters should attach authoritative evidence such as native result files, source dumps, configuration-check output, diffs, or acceptance-test results when the operation contract requires them.

A successful `load_changes` result must include at least a repository-owned `NATIVE_RESULT` or `SOURCE_DUMP` evidence reference. An adapter therefore cannot map a zero native exit directly to `SUCCEEDED` when it has no authoritative load/result or post-load source evidence.

A successful `check_configuration` result must include repository-owned `NATIVE_RESULT` evidence for the authoritative configuration-check observation. A zero Designer/native exit without that observation cannot be labelled `SUCCEEDED`.

A successful `update_database` result must likewise include repository-owned `NATIVE_RESULT` evidence for the authoritative database-update observation. A zero `/UpdateDBCfg` process exit without that result cannot be labelled `SUCCEEDED`.

A successful value-returning operation (`search_code`, `read_text`, `dump_objects`, `run_test`, `read_only_query`, or `read_event_log`) must contain its typed value; an empty collection is a valid value, while `None` means the adapter failed to provide the requested result and cannot be labelled successful.

For `run_test`, transport/execution success is still not acceptance success: `OperationStatus.SUCCEEDED` requires a `TestObservation` whose `passed` field is true. A completed scenario whose assertion failed must be represented as an `ACCEPTANCE_TEST` failure, not as a successful operation carrying `passed=False`.

`run_test` has one deliberately narrow non-success value exception. `FAILED`, `CANCELLED`, or `UNKNOWN` may carry a bounded `TestObservation(passed=False)` together with the mandatory structured execution failure only when at least one semantic test step actually produced a `TestStepObservation`. This preserves observations from steps that executed before assertion failure, timeout, cancellation, runtime/tool failure, or an unknown final state. `UNAVAILABLE`, pre-execution failures, empty observations, every other non-success operation, and every non-success `run_test` with `passed=True` remain value-free. Cleanup failure after a behaviorally passing scenario therefore remains non-success without pretending that the passing observation itself is the failure result.

`TestObservation.summary` is intentionally small durable context and is bounded by `MAX_TEST_SUMMARY_CHARS` (2048). Structured `TestStepObservation` entries are likewise bounded; full assertion output, Enterprise logs, screenshots, or other provider-native payloads belong in bounded `Diagnostic` values or `EvidenceRef` artifacts instead of the summary/observation fields.

`UNKNOWN` is intentionally different from `FAILED`: it means the adapter cannot prove the final mutation state. Unknown mutation state is a bidirectional invariant: it requires both `FailureKind.UNKNOWN_STATE` and `OperationStatus.UNKNOWN`, and such a failure cannot be marked `Retryability.SAFE`; later orchestration must reconcile authoritative state before any retry.

Dedicated statuses are also semantic, not decoration: `UNAVAILABLE` pairs only with `CAPABILITY_UNAVAILABLE`, `CANCELLED` only with `CANCELLED`, and `UNKNOWN` only with `UNKNOWN_STATE`. Those special failure kinds must not be hidden under generic `FAILED`.

Semantic read-only operations (`search_code`, `read_text`, `inspect_metadata`, `check_configuration`, `read_only_query`, and `read_event_log`) cannot report `MUTATED` or `UNKNOWN` mutation state on failure. A contradictory result is rejected at the contract boundary instead of forcing later recovery code to reconcile a mutation that the operation cannot perform.

## Failure mapping

Concrete adapters map native failures once, at the integration boundary. Agent/orchestrator code should branch on the normalized fields rather than reparsing stderr or MCP prose.

| Native condition | Contract representation |
| --- | --- |
| invalid semantic target/arguments | `INVALID_INPUT` |
| tool configured but unavailable/missing prerequisite | `UNAVAILABLE` + `CAPABILITY_UNAVAILABLE` + manifest reason |
| `1cv8.exe`/platform startup failure | `PLATFORM_STARTUP` |
| adapter/MCP process startup failure | `TOOL_STARTUP` |
| bounded operation deadline exceeded | `TIMEOUT` |
| requested cancellation | `CANCELLED` status + `CANCELLED` failure |
| Configurator/file/storage lock | `LOCK_CONFLICT` |
| incompatible active session | `SESSION_CONFLICT` |
| invalid BSL/XML/source before load | `SOURCE_VALIDATION` |
| dump failure | `DUMP` |
| partial/full load failure | `LOAD` |
| Designer/configuration check failure | `CONFIGURATION_CHECK` |
| `UpdateDBCfg` failure | `DATABASE_UPDATE` |
| Enterprise scenario/assertion failure | `ACCEPTANCE_TEST` |
| response lost/ambiguous after mutation may have started | `UNKNOWN` + `UNKNOWN_STATE` + `MutationState.UNKNOWN` |

`INVALID_INPUT`, `CAPABILITY_UNAVAILABLE`, and `SOURCE_VALIDATION` are terminal pre-execution classifications: they are non-retryable and non-mutating. `PLATFORM_STARTUP` and `TOOL_STARTUP` are also necessarily non-mutating because semantic execution has not begun, although a concrete adapter may classify a transient startup problem as safely retryable.

Cancellation and completed verification failures (`CONFIGURATION_CHECK`, `ACCEPTANCE_TEST`) use `Retryability.NEVER`: repeating the unchanged operation cannot turn a cancellation or failed verification into a corrected result. Later orchestration may make a new corrective change and invoke verification again as a new step; it must not blindly retry the identical failure.

`Retryability` reports what the adapter can know locally (`SAFE`, `NEVER`, `AFTER_RECONCILIATION`, `UNKNOWN`). It is evidence for the later retry policy, not permission for the adapter to implement autonomous retry loops.

## Diagnostics and evidence

Raw native output is diagnostic evidence, not an API. `Diagnostic.bounded(...)` caps code/message/raw excerpts before they enter durable task context. Large logs/dumps belong in `EvidenceRef` artifacts with a stable ID/location and optional SHA-256 rather than in unbounded strings. `TestObservation.summary` follows the same bounded-context principle; it is not a log transport.

SHA-256 content identities are strict wherever exposed: both `EvidenceRef.sha256` and `TextSnapshot.sha256` must be exactly 64 hexadecimal characters when present and are normalized to lowercase.

Adapters must sanitize secrets before constructing diagnostics or artifacts.

## Resource identity and scope

Use `ConfigurationTarget`, `SourcePath`, `TestScenarioId`, and `ResourceRef` instead of passing ambiguous native strings through the product-agent layer.

`SourcePath` is canonical portable repository/workspace-relative source identity. Concrete Windows paths belong inside adapters. Portable source paths reject traversal, absolute/drive paths, NUL/control characters, NTFS alternate-data-stream syntax, Windows-forbidden filename characters, reserved DOS device basenames (`CON`, `AUX`, `NUL`, `COM1`...`LPT9`, including Win32 superscript-digit aliases such as `COM¹`/`LPT³`), and components ending in a dot or space. This prevents a semantic path from resolving to a different or hidden Windows object.

`OperationScope.partial(...)` names the exact affected resources. `OperationScope.full()` is explicit and intentionally cannot carry a misleading partial resource list. Later planning/execution code can therefore reject an unnecessary full round-trip when a capability advertises `supports_partial=True`.

## Capability discovery

`CapabilityManifest` is the composition's truthful capability view. Each `Capability` reports:

- whether it is currently available;
- mutation effect (`READ_ONLY`, workspace, infobase, or both);
- partial-operation support;
- whether a recoverable baseline is required before mutation;
- cancellation support;
- limitations and an explicit reason when unavailable.

`_INTRINSIC_CAPABILITY_EFFECT` is the single repository-owned source of truth for semantic mutation effects; read-only result invariants are derived from that mapping instead of maintaining a second independent list. Intrinsic semantic effects cannot be downgraded by an adapter manifest: `search_code`, `read_text`, `inspect_metadata`, `check_configuration`, `read_only_query`, and `read_event_log` are `READ_ONLY`; `write_text` and `dump_objects` mutate the workspace; `load_changes`, `update_database`, and `run_test` mutate the infobase. `run_test` is conservatively classified as infobase-mutating because the current protocol has no scenario-level effect declaration and acceptance scenarios may create or update fixture data. The manifest may still report operation-specific partial support, baseline requirements, cancellation support, and limitations, but it cannot label a mutating semantic operation as read-only.

Installed-but-unusable integrations must report `available=False`; they must not simulate success or silently fall back to a broader/destructive operation.

## Timeout, deadline, and cancellation

Every long-running semantic operation accepts `OperationControls` with optional timeout, absolute timezone-aware deadline, and a provider-neutral `CancellationToken`. A timeout must be finite and strictly positive; NaN and infinite values are invalid because they cannot provide a reliable lifetime bound. Measured operation durations are likewise required to be finite and non-negative so persisted/aggregated result records remain meaningful.

The protocol's shared `DEFAULT_CONTROLS` uses the finite `DEFAULT_OPERATION_TIMEOUT_SECONDS` value of 300 seconds, so callers that omit explicit controls still have a bounded operation lifetime. Freshly constructed `OperationControls()` uses the same finite default, and explicitly removing the timeout is allowed only when a timezone-aware deadline supplies the remaining lifetime bound. Callers may supply a different finite timeout/deadline when an operation has a documented need for another bound; an adapter must not silently turn absent or expired controls into an unbounded native process.

The contract does not prescribe process handling. A concrete adapter owns correct propagation to its process/protocol and must report whether mutation is known, absent, completed, or ambiguous. This keeps cancellation explicit without coupling `agent/` to PowerShell, asyncio subprocesses, MCP, or a model provider.

## Adapter rules

Concrete adapters should:

1. validate semantic inputs before native execution;
2. inspect `CapabilityManifest`/local prerequisites truthfully;
3. translate semantic targets/scopes to native parameters internally;
4. execute the native operation with bounded controls;
5. verify required authoritative evidence;
6. normalize native status/failure/diagnostics exactly once;
7. return only repository-owned contract types.

They must not expose a generic `call_tool(name, json)` / arbitrary command escape hatch to `agent/`.

The real fixture established by Issue #1 is the reference integration environment for proving later #19/#20 adapters against these contracts. In particular, its real evidence demonstrates why process exit, native result, mutation scope, cleanup, and authoritative re-read/check evidence need to be distinct concepts.
