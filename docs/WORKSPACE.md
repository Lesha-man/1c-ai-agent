# Deterministic source workspace

Issue #15 defines the recoverable source-workspace layer used by autonomous attempts. It is deliberately independent of Git and 1C database mutation.

## Boundary

`tools.workspace.Workspace` is the product-facing contract. `integrations.workspace.FilesystemWorkspace` is the first filesystem implementation. The concrete adapter exposes the protocol names `workspace_id` and `root` directly; `workspace_root` remains only a compatibility alias inherited from the original implementation.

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

All product-facing paths use `WorkspacePath` and must be portable workspace-relative paths. Traversal, absolute/drive paths, NUL/control characters, NTFS alternate-data-stream syntax, Windows-forbidden filename characters, reserved DOS device basenames (`CON`, `AUX`, `NUL`, `COM1`...`LPT9`, including `COM¹`/`LPT³` aliases), and path components ending in a dot or space are rejected before filesystem access. Win32 reserved basenames are checked after trimming the basename's trailing spaces/dots, so padded aliases such as `CON .txt` cannot bypass the portable path boundary. If a platform nevertheless allows a non-portable name to appear on disk, scanning reports structured `INVALID_PATH` rather than leaking a raw path-validation exception.

The filesystem implementation rejects symlinks and Windows reparse points inside the approved source scope instead of following them. Workspace path components are inspected with structured error handling, so access-denied or other failed traversal probes surface as repository-owned workspace errors rather than raw OS exceptions. `allowed_roots` limits the mutable/scanned task scope; ancestors of a nested allowed root may be traversed or created only as directories needed to reach that root, but they do not become writable targets themselves. `excluded_roots` removes generated/cache subtrees from snapshots and diffs. On Windows, exclusion comparisons use Windows case-normalization semantics, so aliases such as `generated` and `GENERATED` cannot address the same excluded directory through different casing.

The source root must be a dedicated real directory, not a filesystem root or link/reparse point. Its filesystem identity is recorded at construction and revalidated before operations so replacing the path with another real directory fails closed.

Snapshot state is stored outside the source workspace. A caller-supplied state directory must not exist before construction and must not overlap the source tree. After the newly created state directory identity is recorded, the ownership marker and `blobs/` directory are created **relative to an identity-validated state handle/descriptor**, not by re-resolving the pathname. The resulting blob-directory identity is recorded, and the product-facing subclass then requires its freshly captured state/blob native identities to equal the identities established by base construction before accepting ownership. Replacing `state_root` either before anchored bootstrap or between bootstrap and final capture therefore fails closed without writing marker/blob content into, or later cleaning, the caller-owned replacement. Snapshot blob reads and persistence likewise operate through the recorded blob directory handle/descriptor; every digest entry is verified as a single-link regular non-reparse file before bytes are trusted. Windows cleanup removes the verified owned state directory through held handles. POSIX cleanup removes verified blob files and the ownership marker through already-open descriptors but deliberately retains the final empty `blobs/` directory and its run-owned state parent: POSIX has no `rmdir`-by-open-handle primitive, so deleting either directory by name would reintroduce a substitution race. If construction fails before stable ownership is accepted, the implementation likewise leaves any partially created original state behind instead of attempting pathname-based recursive cleanup.

## Writes, reads, deletes, and rollback

Source reads and writes are byte-oriented so BSL/XML encodings and newline conventions can be preserved exactly by callers. Final source I/O is resolved again at the filesystem boundary rather than trusting an earlier `Path` check:

- on Linux, parent traversal uses `openat2` beneath the recorded workspace root with `RESOLVE_BENEATH`, `RESOLVE_NO_SYMLINKS`, and `RESOLVE_NO_MAGICLINKS`. A write never truncates the pre-existing target inode. It creates an unnamed `O_TMPFILE` inode, writes/fsyncs the requested bytes while that inode has no pathname/hard links, and only then publishes it. Root-level publication stays directly relative to the recorded root descriptor; after publication the adapter revalidates the configured root pathname against the recorded root identity before reporting success, so a concurrent relocation is returned as a structured containment/ambiguous-write failure rather than success. Nested publication is delegated to a short-lived Landlock-confined helper whose handled mutation rights (`MAKE_REG`, `REMOVE_FILE`, `REFER`) are granted only beneath the recorded workspace root; the helper links the private inode and atomically replaces the target through root-relative paths. Moving a previously opened nested parent outside the workspace before publication therefore cannot redirect the final mutation. If `O_TMPFILE`, `openat2`, or the required Landlock publication confinement is unavailable, the unsafe fallback is disabled. The implementation may create **one** parent that was already absent directly beneath the dedicated root; multiple missing parent levels or a missing descendant below an existing movable parent fail closed;
- on non-Linux POSIX systems, source read/write currently fail closed because the implementation has no equivalent root-beneath/private-publish primitive with the same containment guarantee;
- on Windows, mutation parents use held non-reparse handles without delete sharing and missing directories may be created through `FILE_OPEN_IF`. A write validates any existing target, creates a private sibling file relative to the held parent, writes/fsyncs the replacement bytes there, then renames that private handle over the target relative to the same held parent. A failed/partial write therefore leaves the old target bytes intact. Read traversal is separate: it requests only list/traverse/read-attribute/synchronize access while still denying delete sharing, so read-only ACL trees need not grant add/delete rights merely to be read. Native handles rejected by validation or CRT descriptor conversion are closed before failures escape. CRT descriptors for source bytes, snapshot blobs, and the ownership marker explicitly use binary mode so CRLF and `0x1A` bytes are never translated by the Windows text runtime.

Private publication also removes the validation-to-truncation hard-link race. If another process creates a hard link to the old target during a write, that external alias continues to reference the old inode/bytes while the workspace directory entry is replaced with the fully prepared private inode. A write can still return a structured failure if the filesystem topology changes during final publication/revalidation; it must never silently claim that a raced operation succeeded.

Removal uses a stricter platform boundary than ordinary reads. Windows deletes files and empty shape-conflict directories through root-relative handles while held parent handles prevent rename/reparse substitution during the mutation. Linux root-level file removal uses the dedicated root descriptor directly and does **not** require Landlock. Linux nested removal runs in a short-lived helper process whose only handled filesystem mutation rights are `REMOVE_FILE`/`REMOVE_DIR` beneath the already identity-validated workspace-root descriptor; a parent moved outside that hierarchy cannot turn the helper into an outside-workspace remover. If Linux Landlock support is unavailable or cannot be enforced, nested removal fails closed instead of falling back to movable-parent `unlinkat`/`rmdir`. On other POSIX systems, nested removal likewise fails closed until an equivalent kernel-enforced containment primitive is implemented.

Rollback:

1. validates that the snapshot belongs to this workspace;
2. validates snapshot-manifest integrity;
3. preflights each referenced blob as a regular non-link entry and re-hashes **every** referenced content blob before mutation;
4. scans current approved source state;
5. removes files that should not exist in the target snapshot through the platform-safe removal boundary;
6. when a snapshot file must replace an empty directory tree, collapses that tree only through handle/kernel-confined removal rather than pathname `rmdir()`;
7. restores target bytes through the platform-safe private source-write boundary;
8. re-scans and verifies SHA-256/size equality with the target manifest.

A restore failure returns structured `RESTORE_FAILED` diagnostics and does not pretend the workspace is back at baseline. Higher orchestration must treat such state as needing reconciliation. Normal nested additions are rollback-capable on Windows and on Linux when the required Landlock confinement is available; unsupported kernels/platforms fail closed before using an unsafe nested-removal/publication fallback. Portable tests that require a successful nested Linux mutation skip only for explicit missing `openat2`/`O_TMPFILE`/Landlock capability diagnostics; other write failures remain test failures.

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

`cleanup()` removes only verified owned state. On Windows the owned state directory itself is deleted through native handles. On POSIX the owned files/marker are removed through anchored descriptors while the final empty `blobs/` directory and its owned state parent are intentionally retained rather than risking deletion of concurrently substituted caller directories. In either case cleanup is idempotent at the workspace-contract level, unexpected state entries fail closed, the source workspace is never deleted, and further snapshot/read/write/diff operations fail after successful cleanup. Pre-ownership constructor failures deliberately do not invoke recursive cleanup.

## Verification

Unit tests use temporary directories only and require neither Git nor 1C. They cover:

- content-addressed task/attempt snapshots and the public `workspace_id`/`root` protocol accessors;
- added/modified/deleted deterministic diffs, including empty-file and encoding-only byte changes;
- Unicode, CRLF, control-byte, and Windows binary-mode preservation;
- attempt and full-task rollback, including nested additions and file/directory shape conflicts through platform-safe removal where the kernel supports it;
- rollback after an injected partial write failure and structured rollback-failure diagnostics;
- corrupt/unreadable/unpersistable/non-regular blob handling and preflight proving no rollback mutation occurs before integrity passes;
- anchored source reads and snapshot blob read/persistence paths without `Path.read_bytes()` or path-based temp persistence;
- private write publication on Linux and Windows, including hard links created to the old target, nested-parent relocation before Linux publication, root relocation after root-level Linux publication being reported as ambiguous, and injected Windows partial-write failure preserving the old target bytes;
- Windows rejected-handle closure and read traversal without mutation rights;
- allowed/excluded roots, including nested-directory and single-file roots whose ancestors remain traversal-only and Windows case aliases cannot bypass exclusions;
- traversal/drive/ADS and Windows reserved/aliased-name rejection, including padded reserved basenames, plus structured classification of inaccessible probes and non-portable on-disk names;
- Windows deep missing-parent creation, Linux one-parent creation directly beneath the root when confinement is available, Linux multi-parent fail-closed behavior, and Windows parent-handle rename blocking;
- Windows handle-confined removal, Linux Landlock-confined nested removal/publication, Landlock-independent root-level Linux removal/publication, and explicit fail-closed behavior when an equivalent kernel primitive is unavailable;
- source-root, state-root, and blob-store replacement detection, including POSIX substitution after the owned state descriptor is already open;
- cleanup without `shutil.rmtree` path recursion, retained empty POSIX owned directories, ownership-marker mismatch, undecodable-marker cleanup failure, and repeated cleanup;
- bounded patches and binary changes, including `/dev/null` endpoints for binary additions/deletions and stats that remain complete after the retained patch budget is exhausted.
