# Deterministic source workspace

Issue #15 defines the recoverable source-workspace layer used by autonomous attempts. It is deliberately independent of Git and 1C database mutation.

## Boundary

`tools.workspace.Workspace` is the product-facing contract. `integrations.workspace.FilesystemWorkspace` is the first filesystem implementation.

The workspace owns source bytes, snapshots, diffs, and source rollback only. It does not create branches, commit Git history, load changes into 1C, run Designer, or decide retry policy.

## Snapshot model

A task baseline and every attempt snapshot contain a sorted manifest of workspace-relative paths, byte sizes, and SHA-256 digests. Snapshot IDs are SHA-256 digests of the canonical manifest.

Snapshot bytes are stored once in an external content-addressed blob directory. Before restore, **all** blobs referenced by the target snapshot are inspected as regular non-link files, read, and re-hashed before the first workspace mutation. Missing, unreadable, non-regular, linked, changed, or unpersistable blob content is reported as `SNAPSHOT_CORRUPT`; current workspace bytes and extra files remain untouched when that preflight fails.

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

All product-facing paths use `WorkspacePath` and must be portable workspace-relative paths. Traversal, absolute/drive paths, NUL/control characters, NTFS alternate-data-stream syntax, Windows-forbidden filename characters, reserved DOS device basenames (`CON`, `AUX`, `NUL`, `COM1`...`LPT9`, including `COM¹`/`LPT³` aliases), and path components ending in a dot or space are rejected before filesystem access. If a platform nevertheless allows such a non-portable name to appear on disk, scanning reports structured `INVALID_PATH` rather than leaking a raw path-validation exception.

The filesystem implementation rejects symlinks and Windows reparse points inside the approved source scope instead of following them. Workspace path components are inspected with structured error handling, so access-denied or other failed traversal probes surface as repository-owned workspace errors rather than raw OS exceptions. `allowed_roots` limits the mutable/scanned task scope; ancestors of a nested allowed root may be traversed or created only as directories needed to reach that root, but they do not become writable targets themselves. `excluded_roots` removes generated/cache subtrees from snapshots and diffs. On Windows, exclusion comparisons use Windows case-normalization semantics, so aliases such as `generated` and `GENERATED` cannot address the same excluded directory through different casing.

The source root must be a dedicated real directory, not a filesystem root or link/reparse point. Its filesystem identity is recorded at construction and revalidated before operations so replacing the path with another real directory fails closed.

Snapshot state is stored outside the source workspace. A caller-supplied state directory must not exist before construction and must not overlap the source tree. The implementation records both the created state directory's filesystem identity and the content-addressed `blobs/` directory identity, and creates an ownership marker. Snapshot blob reads/writes revalidate both identities and each digest entry's regular-file/link status, while recursive cleanup requires the original state/blob identities plus the exact ownership marker. If either state path or blob-store path is replaced, linked, loses its marker, or the marker is unreadable/undecodable, operations fail with repository-owned structured errors rather than touching ambiguous caller-owned data.

## Writes and rollback

Writes are byte-oriented so BSL/XML encodings and newline conventions can be preserved exactly by callers. Atomic writes are anchored to opened, validated directories rather than re-resolving a previously checked pathname: POSIX uses directory file descriptors with `dir_fd`/no-follow operations, while Windows opens the workspace/parent directories as non-reparse handles and creates/renames the temporary sibling relative to the held parent handle. This prevents a concurrent rename/reparse replacement of an intermediate directory from redirecting the final write outside the approved workspace.

Rollback:

1. validates that the snapshot belongs to this workspace;
2. validates snapshot-manifest integrity;
3. preflights each referenced blob as a regular non-link entry and re-hashes **every** referenced content blob before mutation;
4. scans current approved source state;
5. removes files that should not exist in the target snapshot;
6. atomically restores target bytes through anchored writes;
7. re-scans and verifies SHA-256/size equality with the target manifest.

A restore failure returns structured `RESTORE_FAILED` diagnostics and does not pretend the workspace is back at baseline. Higher orchestration must treat such state as needing reconciliation.

## Diff model

`Workspace.diff(snapshot)` compares a known snapshot to current bytes without Git. It returns:

- stable sorted `DiffStat` entries for added/modified/deleted files;
- deterministic `a/...` / `b/...` unified text diffs;
- a deterministic binary-change marker for undecodable files, using `/dev/null` for the missing side of binary additions/deletions;
- a deterministic byte/state record when bytes changed but decoded text has no unified-diff hunk (for example empty-file presence or encoding-only changes);
- a bounded patch and explicit `truncated=True` when `max_patch_chars` is exceeded.

UTF-8, UTF-8 BOM, and BOM-marked UTF-16 are decoded for readable diffs. Snapshot/rollback correctness remains byte-based regardless of text decoding.

## Cleanup

`cleanup()` removes only the originally created external state directory after state/blob filesystem-identity and ownership-marker verification. It is idempotent. It never deletes the source workspace. After cleanup, further snapshot/read/write/diff operations fail rather than recreating hidden state.

## Verification

Unit tests use temporary directories only and require neither Git nor 1C. They cover:

- content-addressed task/attempt snapshots;
- added/modified/deleted deterministic diffs, including empty-file and encoding-only byte changes;
- Unicode and CRLF byte preservation;
- attempt and full-task rollback, including file/directory shape conflicts;
- rollback after an injected partial write failure;
- structured rollback-failure diagnostics;
- corrupt/unreadable/unpersistable/non-regular blob handling and preflight proving no rollback mutation occurs before integrity passes;
- allowed/excluded roots, including nested-directory and single-file roots whose ancestors remain traversal-only and Windows case aliases cannot bypass exclusions;
- traversal/drive/ADS and Windows reserved/aliased-name rejection plus structured classification of inaccessible probes and non-portable on-disk names;
- deterministic simulated link/reparse-point rejection without relying on OS symlink privileges;
- handle-anchored writes, including a Windows regression proving an opened parent handle blocks renaming that directory out of the workspace during mutation;
- source-root, state-root, and blob-store replacement detection, including fail-closed cleanup preservation;
- caller-owned state safety, ownership-marker mismatch, and undecodable-marker cleanup failure;
- repeated cleanup;
- bounded patches and binary changes, including `/dev/null` endpoints for binary additions/deletions.
