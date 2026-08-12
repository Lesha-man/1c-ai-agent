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

Snapshot state is stored outside the source workspace. A caller-supplied state directory must not exist before construction and must not overlap the source tree. After the newly created state directory identity is recorded, the ownership marker and `blobs/` directory are created **relative to an identity-validated state handle/descriptor**, not by re-resolving the pathname. The resulting blob-directory identity is recorded, and the product-facing subclass then requires its freshly captured state/blob native identities to equal the identities established by base construction before accepting ownership. Replacing `state_root` either before anchored bootstrap or between bootstrap and final capture therefore fails closed without writing marker/blob content into, or later cleaning, the caller-owned replacement. Snapshot blob reads and persistence likewise operate through the recorded blob directory handle/descriptor; every digest entry is verified as a single-link regular non-reparse file before bytes are trusted. Windows cleanup removes the verified owned state directory through held handles. POSIX cleanup removes the verified blob files, blob directory, and ownership marker through the already-open state descriptor but deliberately leaves the final now-empty run-owned state directory inode: POSIX has no `rmdir`-by-open-handle primitive, so a final `stat(name) -> rmdir(name)` would reintroduce a substitution race. If construction fails before stable ownership is accepted, the implementation likewise leaves any partially created original state behind instead of attempting pathname-based recursive cleanup.

## Writes, reads, deletes, and rollback

Source reads and writes are byte-oriented so BSL/XML encodings and newline conventions can be preserved exactly by callers. Final source I/O is resolved again at the filesystem boundary rather than trusting an earlier `Path` check:

- on Linux, parent traversal uses `openat2` beneath the recorded workspace root with `RESOLVE_BENEATH`, `RESOLVE_NO_SYMLINKS`, and `RESOLVE_NO_MAGICLINKS`. A write never truncates the pre-existing target inode. Instead it creates an unnamed `O_TMPFILE` inode in the already root-beneath-opened parent, writes/fsyncs the requested bytes while that inode has no pathname/hard links, publishes it with `linkat(AT_EMPTY_PATH)`, atomically replaces the target directory entry, then root-beneath re-opens the final path and proves it is the same published inode. A hard link created to the old target during the operation therefore retains the old bytes rather than becoming an alias of a destructively modified inode. If `O_TMPFILE` or root-beneath `openat2` is unavailable, the unsafe in-place fallback is disabled. The implementation may create **one** parent that was already absent directly beneath the dedicated root; multiple missing parent levels or a missing descendant below an existing movable parent fail closed;
- on non-Linux POSIX systems, source read/write currently fail closed because the implementation has no equivalent root-beneath/private-publish primitive with the same containment guarantee;
- on Windows, mutation parents use held non-reparse handles without delete sharing and missing directories may be created through `FILE_OPEN_IF`. Read traversal is separate: it requests only list/traverse/read-attribute/synchronize access while still denying delete sharing, so read-only ACL trees need not grant add/delete rights merely to be read. Native handles rejected by validation or CRT descriptor conversion are closed before failures escape. CRT descriptors for source bytes, snapshot blobs, and the ownership marker explicitly use binary mode so CRLF and `0x1A` bytes are never translated by the Windows text runtime.

Windows final source write handles are verified as regular non-reparse single-link files before destructive mutation. Linux avoids the corresponding validation-to-truncate hard-link race entirely by mutating only a private replacement inode and swapping the directory entry after the new bytes are complete. A write can still return a structured failure if the filesystem topology changes during final publication/revalidation; it must never silently claim that a raced operation succeeded.

Removal uses a stricter platform boundary than ordinary reads. Windows deletes files and empty shape-conflict directories through root-relative handles while held parent handles prevent rename/reparse substitution during the mutation. Linux root-level file removal uses the dedicated root descriptor directly and does **not** require Landlock. Linux nested removal runs in a short-lived helper process whose only handled filesystem mutation rights are `REMOVE_FILE`/`REMOVE_DIR` beneath the already identity-validated workspace-root descriptor; a parent moved outside that hierarchy cannot turn the helper into an outside-workspace remover. If Linux Landlock support is unavailable or cannot be enforced, nested removal fails closed instead of falling back to movable-parent `unlinkat`/`rmdir`. On other POSIX systems, nested removal likewise fails closed until an equivalent kernel-enforced containment primitive is implemented.

Rollback:

1. validates that the snapshot belongs to this workspace;
2. validates snapshot-manifest integrity;
3. preflights each referenced blob as a regular non-link entry and re-hashes **every** referenced content blob before mutation;
4. scans current approved source state;
5. removes files that should not exist in the target snapshot through the platform-safe removal boundary;
6. when a snapshot file must replace an empty directory tree, collapses that tree only through handle/kernel-confined removal rather than pathname `rmdir()`;
7. restores target bytes through the platform-safe source write boundary;
8. re-scans and verifies SHA-256/size equality with the target manifest.

A restore failure returns structured `RESTORE_FAILED` diagnostics and does not pretend the workspace is back at baseline. Higher orchestration must treat such state as needing reconciliation. Normal nested additions are rollback-capable on Windows and on Linux when Landlock confinement is available; unsupported kernels/platforms fail closed before using an unsafe nested-removal fallback. Portable unit tests do not assume that Landlock exists; Linux-specific removal coverage probes the real kernel capability separately.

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

`cleanup()` removes only verified owned state. On Windows the owned state directory itself is deleted through native handles. On POSIX the owned contents are removed through the anchored state descriptor and the final empty state directory is intentionally retained rather than risking deletion of a concurrently substituted caller directory. In either case cleanup is idempotent at the workspace-contract level, unexpected state entries fail closed, the source workspace is never deleted, and further snapshot/read/write/diff operations fail after successful cleanup. Pre-ownership constructor failures deliberately do not invoke recursive cleanup.

## Verification

Unit tests use temporary directories only and require neither Git nor 1C. They cover:

- content-addressed task/attempt snapshots;
- added/modified/deleted deterministic diffs, including empty-file and encoding-only byte changes;
- Unicode, CRLF, control-byte, and Windows binary-mode preservation;
- attempt and full-task rollback, including nested additions and file/directory shape conflicts through platform-safe removal where the kernel supports it;
- rollback after an injected partial write failure and structured rollback-failure diagnostics;
- corrupt/unreadable/unpersistable/non-regular blob handling and preflight proving no rollback mutation occurs before integrity passes;
- anchored source reads and snapshot blob read/persistence paths without `Path.read_bytes()` or path-based temp persistence;
- Linux private-inode publication, including a hard link created to the old target during write and target relocation while the replacement inode is being prepared;
- Windows rejected-handle closure and read traversal without mutation rights;
- allowed/excluded roots, including nested-directory and single-file roots whose ancestors remain traversal-only and Windows case aliases cannot bypass exclusions;
- traversal/drive/ADS and Windows reserved/aliased-name rejection plus structured classification of inaccessible probes and non-portable on-disk names;
- Windows deep missing-parent creation, Linux one-parent creation directly beneath the root, Linux multi-parent fail-closed behavior, and Windows parent-handle rename blocking;
- Windows handle-confined removal, Linux Landlock-confined nested removal, Landlock-independent root-level Linux removal, and explicit fail-closed behavior when an equivalent kernel primitive is unavailable;
- source-root, state-root, and blob-store replacement detection, including POSIX substitution after the owned state descriptor is already open;
- cleanup without `shutil.rmtree` path recursion, ownership-marker mismatch, undecodable-marker cleanup failure, and repeated cleanup;
- bounded patches and binary changes, including `/dev/null` endpoints for binary additions/deletions and stats that remain complete after the retained patch budget is exhausted.
