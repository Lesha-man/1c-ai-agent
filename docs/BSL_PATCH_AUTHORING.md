# BSL patch authoring

Initial code authoring and source-corrective repair use a repository-owned exact-fragment patch contract instead of asking the model to repeat complete BSL files.

Each patch is bound to one authorized existing `.bsl` path and its exact current SHA-256. A patch contains bounded `old_fragment` → `replacement` operations. Every `old_fragment` must be non-empty and occur exactly once in the current source snapshot. Multiple operations are resolved against that same immutable snapshot and must not overlap. Insertions use a unique anchor as `old_fragment` and return that same anchor plus the inserted text. Deletions use an empty replacement.

Repository code validates patch shape, UTF-8 encoding, operation/count/text bounds, exact source hash, missing or ambiguous anchors, duplicate/overlapping operations and byte no-ops. Only after these checks does it materialize the complete candidate content into the existing `SourceEdit` contract. The executor then independently re-reads the source, verifies the same expected SHA-256, writes the candidate, verifies exact published bytes, records the actual before/after hashes and bounded diff evidence, and runs the existing authoritative 1C verification flow.

A patch never authorizes a path or mutation. Plan resource authorization remains authoritative. A patch generated for revision A cannot be applied after the source changes to revision B. Unknown or partial mutation handling is unchanged because patch materialization happens before the existing executor mutation boundary.

Provider-facing structured output is deliberately smaller than the legacy full-file output. Ordinary localized edits have explicit per-operation, per-patch and structured-output limits. There is no unlimited full-file fallback: an edit that cannot be represented within the bounded patch contract blocks instead of silently widening model output or mutation authority.

Project-local style references and official 1C documentation remain read-only evidence. They may guide a patch but cannot add mutation targets. Runtime model-profile selection preserves the patch boundary, and repair telemetry continues to account for the underlying provider turn rather than the internal deterministic materialization step.
