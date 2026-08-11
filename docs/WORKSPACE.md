# Deterministic source workspace

Issue #15 defines the recoverable source-workspace layer used by autonomous attempts. It is deliberately independent of Git and 1C database mutation.

## Boundary

`tools.workspace.Workspace` is the product-facing contract. `integrations.workspace.FilesystemWorkspace` is the first filesystem implementation.

The workspace owns source bytes, snapshots, diffs, and source rollback only. It does not create branches, commit Git history, load changes into 1C, run Designer, or decide retry policy.

## Snapshot model

A task baseline and every attempt snapshot contain a sorted manifest of workspace-relative paths, byte sizes, and SHA-256 digests. Snapshot IDs are SHA-256 digests of the canonical manifest.

Snapshot bytes are stored once in an external content-addressed blob directory. Before restore, **all** blobs referenced by the target snapshot are read and re-hashed before the first workspace mutation. Missing or changed blob content is reported as `SNAPSHOT_CORRUPT`; current workspace bytes and extra files remain untouched when that preflight fails.

The original task baseline is retained separately from later attempt snapshots:

```text
task baseline
  -> accepted progress
       -> attempt snapshot
            -> bad attempt
            -> rollback_attempt()
  -> later progress
  -> rollback_task() -> original baseline
```

## Path and ownership safety

All product-facing paths use `WorkspacePath` and must be portable workspace-relative paths. Traversal, absolute/drive paths, NUL/control characters, NTFS alternate-data-stream syntax, Windows-forbidden filename characters, reserved DOS device basenames (`CON`, `AUX`, `NUL`, `COM1`...`LPT9`, including `COM¹`/`LPT³` aliases), and path components ending in a dot or space are rejected before filesystem access.

The filesystem implementation rejects symlinks and Windows reparse points inside the approved source scope instead of following them. `allowed_roots` limits the mutable/scanned task scope; `excluded_roots` removes generated/cache subtrees from snapshots and diffs.

The source root must be a dedicated real directory, not a filesystem root or link/reparse point.

Snapshot state is stored outside the source workspace. A caller-supplied state directory must not exist before construction and must not overlap the source tree. The implementation creates an ownership marker and verifies it before recursive cleanup; if the state path is replaced, linked, or loses its marker, cleanup fails closed rather than deleting ambiguous caller-owned data.

## Writes and rollback

Writes are byte-oriented so BSL/XML encodings and newline conventions can be preserved exactly by callers. Each file write uses a temporary sibling plus `os.replace`, so a failed write does not intentionally expose a half-written target.

Rollback:

1. validates that the snapshot belongs to this workspace;
2. validates snapshot-manifest integrity;
3. preflights and re-hashes **every** referenced content blob before mutation;
4. scans current approved source state;
5. removes files that should not exist in the target snapshot;
6. atomically restores target bytes;
7. re-scans and verifies SHA-256/size equality with the target manifest.

A restore failure returns structured `RESTORE_FAILED` diagnostics and does not pretend the workspace is back at baseline. Higher orchestration must treat such state as needing reconciliation.

## Diff model

`Workspace.diff(snapshot)` compares a known snapshot to current bytes without Git. It returns:

- stable sorted `DiffStat` entries for added/modified/deleted files;
- deterministic `a/...` / `b/...` unified text diffs;
- a deterministic binary-change marker for undecodable files;
- a bounded patch and explicit `truncated=True` when `max_patch_chars` is exceeded.

UTF-8, UTF-8 BOM, and BOM-marked UTF-16 are decoded for readable diffs. Snapshot/rollback correctness remains byte-based regardless of text decoding.

## Cleanup

`cleanup()` removes only the owned external state directory after ownership verification. It is idempotent. It never deletes the source workspace. After cleanup, further snapshot/read/write/diff operations fail rather than recreating hidden state.

## Verification

Unit tests use temporary directories only and require neither Git nor 1C. They cover:

- content-addressed task/attempt snapshots;
- added/modified/deleted deterministic diffs;
- Unicode and CRLF byte preservation;
- attempt and full-task rollback;
- rollback after an injected partial write failure;
- structured rollback-failure diagnostics;
- corrupt-blob preflight proving no rollback mutation occurs before integrity passes;
- allowed/excluded roots;
- traversal/drive/ADS and Windows reserved/aliased-name rejection;
- deterministic simulated link/reparse-point rejection without relying on OS symlink privileges;
- caller-owned state safety and ownership-marker mismatch;
- repeated cleanup;
- bounded patches and binary changes.
