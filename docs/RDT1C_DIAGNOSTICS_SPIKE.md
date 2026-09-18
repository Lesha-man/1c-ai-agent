# RDT1C headless diagnostics spike (#194)

## Decision summary

RDT1C is valuable as an implementation reference for diagnostic workflows, but the evaluated revision should **not** become a runtime dependency or a source-vendoring dependency for the initial autonomous diagnostic surface.

| Capability | Decision | Rationale |
| --- | --- | --- |
| Bounded read-only 1C query | **Repository-native implementation** | The official 1C runtime already supports headless query execution. A real disposable-TEST proof succeeded through `V83.COMConnector` without invoking RDT1C. RDT1C's headless query helper exists, but requires the RDT1C runtime/role and adds broader authority than this capability needs. |
| Event-log search/read | **Repository-native implementation** | RDT1C ultimately uses the platform `ВыгрузитьЖурналРегистрации` API and adds useful filtering/presentation logic. A narrow adapter can call the platform API directly and normalize bounded records without installing the full subsystem. |
| Technological-log analysis | **Repository-native bounded parser for already-collected owned traces; defer collection/DB tracing** | RDT1C contains useful structured parsing ideas, but the implementation is stateful and coupled to RDT1C helpers, threading, process/session state and optional DB-specific tracing. Initial product scope should parse existing run-owned logs only. Universal collection and DB-specific trace/plan work remain separate capabilities. |

No generic `execute_arbitrary_bsl`, code-console, raw RDT1C function dispatch, direct DB mutation, or unrestricted query console should be exposed to the model.

## Evaluated revisions and runtime

- Upstream: `tormozit/RDT1C`.
- Exact upstream revision: `51aa429470f5e17944df73c5f15fb49c9d350adc` (2026-08-22).
- Evaluated repository tree: `bb72f93f9d9887b0615f3eaf98f1cfdcfd80a577`.
- Product baseline used for the spike: `1c-ai-agent` main including merge commit `ac9241ad952b4a861dd7bbf9614b96afce520f17`.
- Real runner: `onec-WIN-SERVER-2016`.
- 1C executable: `C:\Program Files\1cv8\8.3.27.1644\bin\1cv8.exe`.
- Runner proof used a fresh disposable file infobase. The proof task did not install, invoke, or load RDT1C; it did not attempt to inventory unrelated software already present on the host.

## Upstream implementation map

### Query console / query execution

Relevant upstream points at the pinned revision:

- `src/DataProcessors/ирКонсольЗапросов/Ext/ObjectModule.bsl` — large query-console object core. It includes much more than a bounded read-only execution primitive, including console state and additional developer-oriented behavior.
- `src/CommonModules/ирСервер/Ext/Module.bsl::ВыполнитьЗапросЛкс` — exported headless server procedure. It requires the RDT1C role through `ирОбщий.ТребоватьРольИРЛкс`, delegates to the RDT1C common query helper and can return the result via temporary storage.
- Multiple callers instantiate the query-console form and call its execution entry point, confirming that the user-facing console is strongly form-oriented even though a server-side core also exists.

Conclusion: RDT1C proves that headless execution is feasible, but its runtime is unnecessary for the narrow product capability. The product should own validation, bounds, evidence and authorization while using official platform execution.

### Event log

Relevant upstream points:

- `src/DataProcessors/ирАнализЖурналаРегистрации/Ext/ObjectModule.bsl::ВыгрузитьЖурналРегистрацииЛкс` — exported RDT1C event-log extraction path.
- The implementation calls the platform global `ВыгрузитьЖурналРегистрации(...)` into a `ТаблицаЗначений`, then performs RDT1C-specific column/filter handling.
- `src/CommonModules/ирКэш/Ext/Module.bsl::ПустаяТаблицаЖурналРегистрацииЛкс` also calls the platform event-log API directly.

Observed filter concepts include severity/level, transaction status, user, computer, application, event, metadata and server/session-related fields. Those are useful product requirements, but do not require the RDT1C runtime.

### Technological log

Relevant upstream point:

- `src/DataProcessors/ирАнализТехножурнала/Ext/ObjectModule.bsl`.

Concrete reusable design evidence:

- exported `НовыеПараметрыОбработкиФайла(...)`;
- exported `ПрочитатьФайлЖурнала(Параметры)`;
- exported result-merging/server-transfer helpers;
- direct UTF-8 text reading of `.log` files;
- chunked processing (the evaluated implementation uses approximately 2 MB portions);
- structured extraction of event type, source file, OS process, timestamp/moment and duration;
- multi-thread work-queue integration for larger traces.

The same processing object also contains state and optional DB-specific behavior (including DB connection/tracing concerns). Therefore parsing an already-collected trace and configuring/collecting/tracing a live system must remain separate product capabilities.

## Headless/runtime feasibility, privileges and safe-mode implications

| Capability/path | Headless feasibility | Runtime/context requirements | Privilege / safe-mode / external-resource implications |
| --- | --- | --- | --- |
| RDT1C query helper | Yes: exported server procedure exists | RDT1C objects/common modules must be available in the executing configuration/runtime | The helper explicitly requires the RDT1C role. Using it would expand the installed trusted surface far beyond a bounded query capability. |
| Recommended native query backend | Proven on a file TEST through `V83.COMConnector` | A runtime-owned connection to the disposable TEST; file or client-server transport can remain a backend detail | The proof required no external processing and no unsafe-mode exception. Production implementation still needs repository-owned query validation and ordinary 1C permissions to read the requested data. |
| RDT1C event-log analysis | Headless core is feasible; the processing object exposes an exported extraction function | Executing 1C context with access to the event log and RDT1C helper objects | Event-log access rights differ by deployment and must be capability-discovered/fail-closed. RDT1C installation is not justified merely to call the platform event-log primitive. |
| Recommended native event-log backend | Feasible from the platform global event-log API evidenced by RDT1C | Trusted runtime helper/connection on the disposable TEST or supported server context | No arbitrary external processing should be model-controlled. If a helper processing is used internally, safe-mode/external-resource settings are runtime-owned and fixed by repository policy, never selected by the model. |
| RDT1C tech-log analysis | Core parsing functions are callable, but the object is stateful and uses RDT1C common helpers/threading | File access to technological-log directories; optional advanced paths introduce server/DB context | Reading an existing owned trace can be read-only. Configuring collection, accessing arbitrary server paths, or DB tracing can require elevated filesystem/server/DB privileges and must not inherit read-only classification. |
| Recommended bounded tech-log parser | Yes for already-collected run-owned files; no 1C UI is required | Repository-owned trace directory, canonical path/fingerprint, streaming parser | No infobase safe-mode change is needed for an out-of-process parser. Collection/configuration and DB-specific tracing are explicitly deferred to separate policy-controlled capabilities. |

The preferred architecture does not require giving the model permission to load external processings, disable safe mode, choose server filesystem paths, or supply DB credentials. If a future backend uses a trusted external processing/extension as an implementation detail, its identity and safe-mode/resource permissions must be fixed by repository configuration and exposed only as backend provenance/capability facts.

## Real headless proof

A repository-owned Runner Ops experiment demonstrated that the official 1C runtime can execute a query headlessly without invoking RDT1C.

Exact operation:

1. create a fresh disposable file infobase;
2. instantiate `V83.COMConnector`;
3. connect to the fresh infobase;
4. create the platform `Query` object;
5. execute the fixed probe query `SELECT 1 AS ProbeValue`;
6. read the first result value and require it to equal `1`;
7. release all COM objects, force finalization, and check for new residual `1cv8*` processes;
8. remove the disposable infobase.

Successful evidence:

- Runner Ops commit: `79807338ef25a4561a6aa9124610ca1321ab3f03`.
- Runner Ops run: `#86`, run id `35271754561`.
- Task exit code: `0`.
- Fixed query SHA-256: `15a833348b83e2e91d8a4d5ff407617b3bfefe6a732e6d8caa1bd9baa3ed23d9`.
- Result value: `1`.
- Fresh infobase creation: approximately `2043.9 ms`.
- COM connection: approximately `2263 ms`.
- Query execution/result read: approximately `29 ms`.
- New residual 1C processes after COM release: `0`.
- RDT1C was not invoked or loaded by the proof task, and the task performed no RDT1C installation step.

This proves feasibility of the execution mechanism only. It does **not** mean arbitrary model-supplied query text is safe. A production capability must validate the query contract repository-side before execution.

### Measurement boundaries

The Runner Ops proof is intentionally narrow evidence, not a performance benchmark:

- it measured only one fixed query on a fresh **file** infobase under 1C **8.3.27.1644**;
- it did not measure realistic data volumes, event-log extraction latency, technological-log parser throughput/memory, timeout/cancellation behavior, or client-server execution;
- no minimum supported 1C platform/configuration version was established beyond the observed 8.3.27.1644 environment; a production backend must declare and capability-check its supported runtime assumptions;
- direct RDT1C installation/loading overhead was not measured because the recommended initial designs do not depend on the RDT1C runtime, so that unmeasured performance is not a basis for the decision;
- the `rdt1c_installed: false` field written by the proof script is a task-declared scenario marker, **not** a host software inventory result. The supported claim is only that this task did not install, invoke, or load RDT1C.

The experiment invoked the 1C platform and local PowerShell/COM only; it did not call a model/provider endpoint. Any later production diagnostic implementation still needs dedicated bounded-load and cancellation tests for its exact backend.


## Safety and lifecycle matrix

| Capability | Initial mutation effect | Required trust boundary | Main hidden risks | Initial bounds/cleanup |
| --- | --- | --- | --- | --- |
| `execute_readonly_query` | `READ_ONLY` only after validation | Disposable TEST connection is runtime-owned; model supplies semantic query intent only through a validated schema | unsafe/unbounded query text, expensive query, external sources, excessive rows/text, leaking private data | hard timeout; validated read-only grammar/policy; parameter binding; row/column/cell/total-byte limits; exact candidate/infobase identity; close result/COM connection; no arbitrary BSL |
| `search_event_log` | `READ_ONLY` | Runtime-owned TEST and explicit bounded filter/time window | sensitive users/computers/data/error text, huge log windows, privilege differences, stale file/event-log source | hard time window; max records/text bytes; field allowlist/redaction; platform/backend provenance; explicit truncation; no production target in autonomous workflow |
| `analyze_tech_log` on existing owned trace | `READ_ONLY` | Trace path must be run-owned and canonical; no arbitrary filesystem path | very large logs, malformed records, private SQL/parameters, CPU/memory pressure, path/reparse escape | canonical owned trace root; max files/bytes/events; streaming/chunk parsing; bounded diagnostics; content fingerprints; explicit truncation |
| tech-log collection/configuration | **not classified as read-only** | Separate future capability with explicit runtime mutation policy | platform configuration changes, persistent trace files, process/session lifecycle | deferred from initial implementation |
| DB-specific tracing/plans | **not classified as read-only by default** | Separate explicit DB/backend policy | DB credentials/privileges, direct DB coupling, server-side trace lifecycle | deferred from initial implementation |

Timeout/cancellation must use the repository's existing structured failure semantics. If a future diagnostic action can alter runtime/session/log configuration, its outcome cannot be reported as `READ_ONLY` merely because the returned data is diagnostic.

## Proposed normalized machine-oriented results

These are semantic contracts, not RDT1C-native objects.

### Bounded query result

```text
backend_identity / platform_version
candidate_or_test_identity
query_fingerprint
selection_reason / validated_query_class
columns[]: name + normalized type
rows[]: bounded scalar cells
row_count_returned
truncated: bool
limits
elapsed_ms
diagnostics[]
```

The model must not receive a generic native execution handle. Parameters are data, not code.

### Event-log result

```text
backend_identity / platform_version
test_identity
filter_fingerprint + time_window
entries[]:
  timestamp
  level/status/event
  application/session/user/computer (policy-redacted where required)
  metadata/data reference when safely resolvable
  bounded transaction/comment/error text
returned_count
truncated: bool
elapsed_ms
diagnostics[]
```

### Technological-log analysis result

```text
backend_identity / parser_version
trace_source_fingerprints[]
filter / limits
events[]:
  timestamp
  duration_ms
  event_name
  process/session/context fields when present
  db/sdbl/sql identity or bounded hash/text when policy permits
  error/wait/lock classification when deterministically parsed
returned_count
truncated: bool
bytes_scanned
elapsed_ms
diagnostics[]
```

Unknown fields from newer platform trace formats must remain explicit rather than being silently dropped into fabricated semantics.

## Licensing and maintenance

At the evaluated RDT1C revision:

- GitHub repository metadata reports no detected repository license (`license: null`).
- The pinned root/tree contains no `LICENSE` or `COPYING` file.
- Repository search did not identify a clear project license declaration.

Therefore this spike treats upstream source as inspection evidence only. It does **not** vendor, fork, or port substantial RDT1C code. Any future proposal to copy implementation code requires a separately verified license/permission basis first.

This licensing uncertainty is an additional reason to prefer repository-native implementations when the official 1C platform already exposes the necessary primitive.

Maintenance risks of a direct RDT1C backend would also include dependency on internal RDT1C objects/common modules/roles and a much broader installed capability surface than the agent should expose.

## Fit with repository architecture

Merged #160 already provides provider-neutral backend identity and composition (`tools/backends.py`, `OneCToolBackend`, runtime backend identities). The diagnostic contracts should follow the same principle:

```text
agent semantic diagnostic request
  -> repository-owned validated diagnostic capability
  -> selected backend (official/repository-native first)
  -> normalized bounded evidence
```

Do not add planner/orchestrator APIs named after RDT1C objects or functions. Backend/version provenance must be durable, and backend unavailability must remain distinct from a diagnostic assertion/result failure.

The existing operation model already has `READ_ONLY`, timeout/cancellation/unknown classifications and bounded evidence concepts. Diagnostic capability names/result types can extend that model without granting mutation authority.

## Follow-up implementation boundaries

After this spike is merged, implementation work should be split by materially different trust/runtime surfaces rather than by RDT1C screens:

1. provider-neutral **read-only runtime diagnostics**: validated bounded 1C query + event-log search using official platform mechanisms and the merged #160 backend seam;
2. **bounded technological-log parser** for already-collected run-owned traces, with universal collection and DB-specific tracing explicitly deferred.

These follow-ups should be opened only after #194 is complete, in accordance with repository work-in-progress rules. No follow-up should introduce RDT1C code vendoring unless licensing is independently resolved.

## Final assessment

The spike answers the original question with a narrower product direction than "integrate RDT1C":

- RDT1C demonstrates mature diagnostic workflows and useful data-shaping ideas.
- Query and event-log primitives are already available through official 1C mechanisms and should be repository-native.
- Tech-log parsing is valuable, but the initial product should parse only owned existing traces with a small, independently implemented parser contract.
- RDT1C remains a reference/possible future backend only if licensing and runtime-isolation costs are later resolved.
- Arbitrary BSL/code-console access remains explicitly excluded.
