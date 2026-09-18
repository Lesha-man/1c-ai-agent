# Runtime diagnostics

Issue #214 adds two repository-owned, provider-neutral read-only diagnostics for a task-owned
disposable file TEST:

- `read_only_query`: one repository-validated SELECT-style 1C query with scalar parameters and
  bounded rows, columns, cells, total returned text and duration;
- `read_event_log`: a bounded semantic event-log window with optional event/level/application/
  session/transaction/metadata/data-reference filters and bounded record/text output.

The product contract is `tools.runtime_diagnostics`. Native execution is isolated in
`integrations.onec_runtime_diagnostics` and a fixed repository-owned PowerShell bridge. Request
data is passed through an owned JSON file; no model value is interpolated into PowerShell
`-Command`, BSL, COM method names or provider dispatch.

The first backend uses the official `V83.COMConnector` against the task-owned disposable file
infobase only. Immediately before every bridge launch it re-attests the repository disposable-run
marker plus real non-link/reparse run-root, infobase and `1Cv8.1CD` paths; the caller's disposable
flag alone never authorizes a connection. The backend identity and platform revision are carried in
every successful structured result and the normalized `OperationResult` records duration,
failure/truncation and an authoritative bounded JSON `NATIVE_RESULT` artifact.

Query validation rejects batches/comments, temporary-table semantics, locking and known
mutating/native-execution tokens before the bridge starts. Timeout/cancellation operate through
the repository owned-process runner and terminate only the owned bridge process tree.

Event-log export applies the requested time window through the official global-context
`UnloadEventLog` / `ВыгрузитьЖурналРегистрации` API. The platform's fifth argument is treated
as a bounded raw-record count (never as bytes): the bridge scans at most 4,096 native records and
sets `native_record_limit` conservatively when that bound is reached. It then normalizes and
post-filters supported semantic fields; returned records are independently capped at 1,000 and by
the request-specific text budgets. Unknown provider payloads are not exposed.

This capability is not production/customer-infobase automation and does not expose arbitrary
BSL, query-console/native function dispatch, RDT1C runtime APIs, technological-log collection or
DB-specific plans.
