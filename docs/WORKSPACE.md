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

Snapshot state is stored outside the source workspace. A caller-supplied state directory must not exist before construction and must not overlap the source tree. After the newly created state directory identity is recorded, the ownership marker and `blobs/` directory are created **relative to an identity-validated state handle/descriptor**, not by re-resolving the pathname. The resulting blob-directory identity is recorded, and the product-facing subclass then requires its freshly captured state/blob native identities to equal the identities established by base construction before accepting ownership. Replacing `state_root` either before anchored bootstrap or between bootstrap and final capture therefore fails closed without writing marker/blob content into, or later cleaning, the caller-owned replacement. Snapshot blob reads and persistence likewise operate through the recorded blob directory handle/descriptor; every digest entry is verified as a single-link regular non-reparse file before bytes are trusted. Cleanup reopens those exact owned directories, validates their identities and marker, removes only blob files plus the marker through anchored handles/descriptors, and then removes the owned directories; it does not recursively follow a re-resolved caller path. If construction fails before stable ownership is accepted, the implementation intentionally leaves any partially created original state behind instead of attempting pathname-based recursive cleanup; this may orphan a small owned directory, but cannot delete a concurrently substituted caller directory.

## Writes, reads, deletes, and rollback

Source reads and writes are byte-oriented so BSL/XML encodings and newline conventions can be preserved exactly by callers. Final source I/O is resolved again at the filesystem boundary rather than trusting an earlier `Path` check:

- on Linux, final file opens use `openat2` beneath the recorded workspace root with `RESOLVE_BENEATH`, `RESOLVE_NO_SYMLINKS`, and `RESOLVE_NO_MAGICLINKS`; a parent moved outside the root therefore cannot redirect the final read/write open. Before recovery from a missing final target, the direct parent is itself probed with root-beneath `openat2`; if that parent was observed and then disappears before the final create, the write fails closed instead of recreating it. The implementation may create **one** parent that was already absent directly beneath the dedicated workspace root with `mkdirat(root_fd, ...)` and then re-open it through root-beneath `openat2`. Multiple missing parent levels, or a missing descendant below an already existing movable parent, fail closed because Linux has no root-beneath `mkdir` primitive that can preserve the same containment guarantee. After a destructive write is flushed, the path is re-opened beneath the recorded root and its `(st_dev, st_ino)` identity is compared with the still-open mutated descriptor; if the target was relocated or replaced after the original `openat2`, the operation reports a containment failure instead of claiming success;
- on non-Linux POSIX systems, source read/write currently fail closed because the implementation has no equivalent root-beneath primitive that preserves the same containment guarantee; it does not fall back to a weaker parent-descriptor mutation path;
- on Windows, each parent is opened relative to a held non-reparse root/parent handle without delete sharing; missing parent directories may be created through `FILE_OPEN_IF`, and the final read/write target is opened relative to the held parent handle. Native handles rejected by regular-file/hard-link validation, or by CRT descriptor conversion, are closed before the failure escapes so a rejected target is not left locked against corrective rename/delete.

The final source handle is verified as a regular non-reparse file with exactly one hard link before destructive write mutation. Windows and Linux writes open without truncation, validate the target first, and only then truncate/write/fsync. A workspace hard link to a caller-owned inode is therefore rejected before mutation. Writes may still partially mutate an otherwise valid requested file if the underlying truncate/write/fsync fails, or if Linux detects that the target was relocated during mutation; these failures are reported rather than being presented as successful writes, and the workspace retains task/attempt snapshots for reconciliation and rollback.

Removal uses a stricter platform boundary than ordinary reads. Windows deletes files and empty shape-conflict directories through root-relative handles while held parent handles prevent rename/reparse substitution during the mutation. Linux root-level file removal uses the dedicated root descriptor directly and does **not** require Landlock. Linux nested removal runs in a short-lived helper process whose only handled filesystem mutation rights are `REMOVE_FILE`/`REMOVE_DIR` beneath the already identity-validated workspace-root descriptor; a parent moved outside that hierarchy cannot turn the helper into an outside-workspace remover. The helper still performs root-beneath target opens before mutation and never receives arbitrary paths. If Linux Landlock support is unavailable or cannot be enforced, nested removal fails closed instead of falling back to movable-parent `unlinkat`/`rmdir`. On other POSIX systems, nested removal likewise fails closed until an equivalent kernel-enforced containment primitive is implemented.

Rollback:

1. validates that the snapshot belongs to this workspace;
2. validates snapshot-manifest integrity;
3. preflights each referenced blob as a regular non-link entry and re-hashes **every** referenced content blob before mutation;
4. scans current approved source state;
5. removes files that should not exist in the target snapshot through the platform-safe removal boundary;
6. when a snapshot file must replace an empty directory tree, collapses that tree only through handle/kernel-confined removal rather than pathname `rmdir()`;
7. restores target bytes through anchored final file opens;
8. re-scans and verifies SHA-256/size equality with the target manifest.

A restore failure returns structured `RESTORE_FAILED` diagnostics and does not pretend the workspace is back at baseline. Higher orchestration must treat such state as needing reconciliation. Normal nested additions are rollback-capable on Windows and on Linux when Landlock confinement is available; unsupported kernels/platforms fail closed before using an unsafe nested-removal fallback.

## Diff model

`Workspace.diff(snapshot)` compares a known snapshot to current bytes without Git. It returns:

- stable sorted `DiffStat` entries for added/modified/deleted files;
- deterministic `a/...` / `b/...` unified text diffs;
- a deterministic binary-change marker for undecodable files, using `/dev/null` for the missing side of binary additions/deletions;
- a deterministic byte/state record when bytes changed but decoded text has no unified-diff hunk (for example empty-file presence or encoding-only changes);
- a bounded patch and explicit `truncated=True` when `max_patch_chars` is exceeded.

Patch rendering is streaming with respect to retained output: once the caller's character budget is exhausted, additional patch text is not accumulated, while the diff generator continues only as needed to compute complete per-file statistics. The final combined patch therefore never needs to materialize the full unbounded configuration diff before truncation.

UTF-8, UTF-8 BOM, and BOM-marked UTF-16 are decoded for readable diffs. Snapshot/rollback correctness remains byte-based regardless of text decoding.

## Cleanup

`cleanup()` removes only the originally created external state after stable state/blob identities have been captured and accepted. It validates those identities and the exact ownership marker while operating through opened directory handles/descriptors. The state layout is intentionally narrow (`blobs/` plus the ownership marker); unexpected state entries make cleanup fail closed instead of recursively deleting ambiguous data. Cleanup is idempotent after a successful removal and never deletes the source workspace. After cleanup, further snapshot/read/write/diff operations fail rather than recreating hidden state. Pre-ownership constructor failures deliberately do not invoke recursive cleanup.

## Verification

Unit tests use temporary directories only and require neither Git nor 1C. They cover:

- content-addressed task/attempt snapshots;
- added/modified/deleted deterministic diffs, including empty-file and encoding-only byte changes;
- Unicode and CRLF byte preservation;
- attempt and full-task rollback, including nested additions and file/directory shape conflicts through platform-safe removal where the kernel supports it;
- rollback after an injected partial write failure;
- structured rollback-failure diagnostics;
- corrupt/unreadable/unpersistable/non-regular blob handling and preflight proving no rollback mutation occurs before integrity passes;
- anchored source reads and snapshot blob read/persistence paths without `Path.read_bytes()` or path-based temp persistence;
- hard-linked source write rejection before external inode mutation, plus Windows rejected-handle closure so validation failures do not leave targets locked;
- allowed/excluded roots, including nested-directory and single-file roots whose ancestors remain traversal-only and Windows case aliases cannot bypass exclusions;
- traversal/drive/ADS and Windows reserved/aliased-name rejection plus structured classification of inaccessible probes and non-portable on-disk names;
- deterministic simulated link/reparse-point rejection without relying on OS symlink privileges;
- Windows deep missing-parent creation, Linux one-parent creation directly beneath the root, Linux multi-parent fail-closed behavior, Windows parent-handle rename blocking, Linux `openat2` parent races, and post-open Linux target-relocation detection before a write can be reported successful;
- Windows handle-confined removal, Linux Landlock-confined nested removal, Landlock-independent root-level Linux removal, and explicit fail-closed behavior when an equivalent kernel primitive is unavailable;
- anchored root-level deletion plus nested rollback on supported Windows/Linux hosts;
- source-root, state-root, and blob-store replacement detection, including state replacement both before anchored ownership bootstrap and before final subclass capture, fail-closed cleanup preservation, and constructor-failure replacement preservation;
- cleanup without `shutil.rmtree` path recursion, ownership-marker mismatch, and undecodable-marker cleanup failure;
- repeated cleanup;
- bounded patches and binary changes, including `/dev/null` endpoints for binary additions/deletions and stats that remain complete after the retained patch budget is exhausted.
