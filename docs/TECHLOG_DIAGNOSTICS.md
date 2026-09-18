# Bounded technological-log analysis

Issue #215 adds a repository-native **read-only** parser for already-collected technological-log
artifacts. It does not configure 1C technological-log collection, read arbitrary server paths,
invoke RDT1C, run BSL, or access a DB directly.

## Trust boundary

The backend is constructed with one trusted `owned_root`. A request contains only a portable
relative `SourcePath` below that root. Before reading, the parser rejects path escapes,
symlinks/reparse points and non-regular source entries. Directory traversal is itself bounded before sorting/materializing entries and must complete its
safety inspection; exceeding the directory-entry validation bound fails closed rather than treating
an uninspected tree as trusted. Regular trace files must also be single-link files, so a hard link
inside the approved root cannot be used as an alias for an external inode.

Only regular `.log` files are analyzed. A directly selected non-`.log` file and invalid UTF-8
fail closed. UTF-8 decoding is incremental, so byte/record bounds may split a multibyte character
without fabricating an encoding failure; a byte-boundary cut remains explicit truncation. Other regular files inside a selected directory are not interpreted as traces.

## Bounds and data minimization

`TechLogLimits` bounds files parsed, validated directory entries, bytes, records, returned events,
record bytes (including retained continuation text), parsed fields, output text and
correlation/unknown-field state. File enumeration is
deterministic. Hitting parse/output limits returns a successful but explicitly `truncated`
analysis with reason codes; input-format or trust failures are structured failures.

The parser streams source lines and never copies the trace. SQL/query text, exception messages,
lock details and contexts are represented by SHA-256 by default. Text excerpts are available only
when the trusted backend setting `allow_sensitive_text_excerpts` is enabled; model/request data
cannot enable that setting.

Correlation values are also hashed. Duplicate correlation keys with different values are marked
ambiguous. Missing correlation identifiers are marked incomplete. Malformed/truncated records are
counted and any emitted event is marked `parse_incomplete`; the parser does not invent missing
fields or an absolute timestamp when only the within-hour technological-log moment is present.

## Semantic result

`tools.techlog` owns provider-neutral request/result types. `integrations.techlog` implements
`RepositoryTechnologicalLogAnalyzer` with durable `ToolBackendIdentity` provenance
(`repository-techlog`, parser revision `techlog-parser-v1`). The contract normalizes:

- event moment and duration;
- event name/level and high-value error/slow/wait/lock/deadlock/database/call classes;
- bounded process/thread facts;
- hashed correlation identities;
- hashed sensitive message/SQL payloads with optional trusted excerpts;
- per-file scanned/full fingerprints and completeness;
- bytes/records/malformed/correlation counters and explicit truncation reasons.

Timeout and cancellation are always read-only `NOT_MUTATED` outcomes. Collection/configuration,
live server tracing, DB-specific plans and customer/production host diagnostics remain separate
future capabilities.
