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
infobase only. It derives the expected `comcntr.dll` from the configured 1C platform bin, requires
the current COM registration to resolve to that exact installation before advertising the
capability, and the fixed bridge independently attests the actually loaded module before connecting.
Immediately before every bridge launch it also re-attests the repository disposable-run marker plus
real non-link/reparse run-root, infobase and `1Cv8.1CD` paths; the caller's disposable flag alone
never authorizes a connection. The backend identity and platform revision are therefore tied to the
platform that actually executes diagnostics. The normalized `OperationResult` records duration,
failure/truncation and an authoritative bounded JSON `NATIVE_RESULT` artifact whose byte allowance
is derived from request text/structure bounds and worst-case JSON escaping.

Query validation rejects batches/comments, temporary-table semantics, locking and known
mutating/native-execution tokens before the bridge starts. Native 1C compiler diagnostics are kept
bounded and recognizable syntax/parameter validation failures are returned as non-retryable invalid
input. Timeout/cancellation operate through the repository owned-process runner and terminate only
the owned bridge process tree; an unconfirmed termination is never reported as a safely retryable
timeout and requires owned-process reconciliation first.

Event-log export applies the requested time window through the official global-context
`UnloadEventLog` / `ВыгрузитьЖурналРегистрации` API. The platform's fifth argument is treated
as a bounded raw-record count (never as bytes): the bridge scans at most 4,096 native records and
sets `native_record_limit` conservatively when that bound is reached. It then normalizes and
post-filters supported semantic fields; returned records are independently capped at 1,000 and by
the request-specific text budgets. Filtered identity fields that may be display-truncated carry
fixed SHA-256 attestations over their untruncated native values, so repository-side semantic
validation remains exact without bypassing the text budgets. Unknown provider payloads are not
exposed.

This capability is not production/customer-infobase automation and does not expose arbitrary
BSL, query-console/native function dispatch, RDT1C runtime APIs, technological-log collection or
DB-specific plans.
