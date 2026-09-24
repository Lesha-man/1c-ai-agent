# Realistic owner-CF benchmark

Issue #34 is a separate post-Alpha benchmark. It does not change the Golden pack,
Golden thresholds, or Product Alpha release semantics.

The broad paid realistic benchmark remains disabled and its previously enabled workflow is
retained only as inert repository test data. The separate single-task
`Realistic Luna Canary` is enabled automatically for same-repository pull requests selected by
the 1C smoke workflow and runs as an exact-head gate for the managed-form extension-first path;
it does not reactivate the multi-task benchmark.

## Source and trust boundary

The only realistic source is the owner-controlled profile `owner-real-cf`. The fixed
runner-local CF path and the code that reads it belong to trusted repository policy,
not candidate code. The retained paid benchmark contract, when explicitly re-enabled,
performs this sequence:

1. hashes the owner CF;
2. creates a fresh disposable TEST infobase;
3. loads the CF, updates the database configuration, checks it with Designer, and
   dumps a hierarchical base-source tree under `RUNNER_TEMP`;
4. when the owner declares effective extensions, prepares immutable source snapshots
   and restores those active safe-mode extensions into every fresh TEST infobase;
5. checks out and installs the exact candidate SHA before private-source access;
6. starts the trusted paid-model budget broker;
7. invokes the candidate benchmark with the prepared base source, a trusted runtime
   config bound to the effective-extension snapshots, trusted
   `ONEC_REALISTIC_SOURCE_PROFILE` / `ONEC_REALISTIC_CF_SHA256`, and exact
   product-SHA attestations;
8. verifies the source/CF again and deletes all private run state.

The candidate never chooses the CF path or owner extension manifest and never uploads
CF bytes or dumped source. Only `profile + cf_sha256` identify the base source in the
candidate machine report; the trusted wrapper adds only the bounded effective profile
and extension count to the publishable summary.

The production COW quick generation scan is a scalability optimization, not a
cryptographic adversarial-integrity boundary. It relies on filesystem metadata and
generation identity rather than rehashing every source byte between exact checkpoints.
A hostile out-of-band writer capable of preserving or spoofing the observed generation
metadata is outside this fast-path threat model. Exact SHA-backed boundaries remain in
place for authoritative snapshot/reopen/restore/mutation/final evidence. The realistic
benchmark harness satisfies the fast-path trust assumption by giving each task a fresh
runner-owned source copy, keeping candidate mutations inside the product-owned COW
lifecycle, and applying the independent source/oracle checks below.

## Runtime-derived scored tasks

No configuration object names, source manifest, or task pack are committed for the
private source. Scored mutations are derived from the base layer while immutable
pre-existing extensions remain part of discovery and of every task's effective TEST state. `tests/realistic/private_tasks.py` derives five deterministic repairs
from the prepared hierarchical tree at run time:

- localized user-facing BSL text corruption;
- inverted boundary/business-rule comparison;
- premature return in a managed-form module;
- metadata synonym corruption;
- ambiguous duplicate-procedure target.

The task IDs are stable opaque IDs. Object names and paths exist only inside
runner-local task state/raw reports and are never copied to the GitHub artifact.

Each task starts from a fresh copy of the pristine prepared source. The harness applies
one deterministic, syntactically loadable seed mutation, runs Product Alpha in
`ChangeMode.DIRECT`, and grades the result against a whole-tree path+size oracle with
SHA-256 content checks for every scored target path. The task bootstrap itself must
create and update a fresh TEST infobase before Product Alpha can act. A successful
edit/load exit code is not sufficient.

## Verification

Every scored task requires all of the following:

- Product Alpha reaches `completed` without a runtime blocker;
- the complete workspace path+size shape matches the pristine private-source oracle,
  with SHA-256 content equality required for every scored target path;
- an independent targeted dump from the task TEST infobase exactly matches the
  corresponding pristine metadata object under the same path+size plus target-content
  SHA-256 oracle;
- an independent Designer configuration check succeeds against that same task TEST
  infobase;
- protected repository paths remain unchanged;
- provider/session and run-owned state cleanup succeed.

The harness also runs a fresh effective-source preflight before scoring any task,
including restoration of every trusted pre-existing extension. All task
workspaces/infobases and effective-extension snapshots are disposable.

## Production runtime dependency

The benchmark intentionally runs the same Product Alpha runtime classes used by normal
local execution. Performance or scalability defects discovered here are fixed in
production follow-up work such as #190, then consumed by this benchmark after those
changes merge to `main`. Benchmark-only workspace, discovery, planner, or MCP
accelerations are not part of the scored runtime contract.

## Metrics and failure categories

The realistic report reuses the Product Alpha benchmark telemetry model and adds
realistic discovery/change-surface metrics:

- planner/model turns and token usage;
- discovery candidates, selected resources, snippets, context bytes/tokens, truncation;
- dump/load/Designer/database/Enterprise operation counts and timings;
- full-configuration round trips;
- wall time, attempts/retries, unrelated changes, cleanup, and independent verification;
- performance-cliff flags.

Failures are classified into the bounded trusted set used by the protected workflow
contract: `product-bug`, `unsupported-breadth`, `safety-boundary`, `needs-human`,
`upstream-tool`, and `benchmark-environment`.

Scored task failures are benchmark results. The trusted wrapper is designed to publish
only a sanitized summary with the private profile/hash, exact product SHA, aggregate
metrics, budget state, and opaque follow-up task IDs/categories. Raw reports and
source-aware diagnostics remain runner-local and are deleted.

## Agent-triggerable unpaid preflight

An owner can request the non-paid preparation boundary for an open same-repository PR by posting:

```text
/realistic-preflight <lowercase-full-40-hex-PR-head>
```

The command is accepted only from the repository owner and only when the supplied SHA is the PR's
exact current head. GitHub loads the trusted `issue_comment` workflow from the current
default-branch `main`, never from candidate workflow code. The workflow pins that exact `main`
SHA and rechecks both it and the PR head immediately before private-source access and again before
publishing the result. Native branch protection is not required, which keeps this path available
for a private repository on GitHub Free. Forks, closed PRs, non-PR comments, malformed commands,
stale SHAs and a changed trusted `main` cannot reach the private CF.

Every preflight job runs on the local labelled self-hosted Windows runner; GitHub-hosted runners
are not used. Authorization requires a successful exact-head CI run and verifies that the
candidate preserved the trusted `.github/workflows/ci.yml` definition. The preflight then checks
out candidate content as non-executed data, loads trusted policy/runtime from the pinned `main`
workflow SHA, and prepares `owner-real-cf` in a fresh disposable TEST. Trusted steps run
CREATEINFOBASE, `/LoadCfg`, `/UpdateDBCfg`, `/CheckConfig`, a hierarchical dump and integrity
validation. Run-owned prepared source, TEST, runtime and diagnostics are cleaned on success and
failure.

The unpaid workflow has no provider secrets, paid broker or candidate benchmark model loop. As
soon as local authorization begins, a pending status on the candidate commit exposes the run URL
before fallible PR, default-branch and CI attestation calls. Authorization errors and the final
report update the same `realistic-preflight/local` status with only pass/fail, safe phase/category
and run URL. This avoids making PR-comment permission a prerequisite for local execution and lets
coding agents discover the run from the already-known candidate SHA. Paid execution is currently
not dispatchable from GitHub Actions; restoring it requires an explicit repository change.

## Paid execution

The broad paid realistic benchmark and `/realistic-paid` command entrypoint remain disabled.
The previously enabled multi-task workflow is retained at
`tests/realistic/data/realistic-benchmark-enabled.yml` as inert test data. Separately,
`.github/workflows/realistic-luna-canary.yml` runs one managed-form task automatically for
same-repository pull requests covered by the 1C smoke workflow. It uses GPT-5.6 Luna through
`extension-first`; the task-owned extension is loaded into disposable TEST while the prepared
base source is required to remain unchanged.

The retained contract requires, if it is deliberately restored in a future change:

- a full exact candidate `product_ref`;
- explicit paid-run authorization;
- a trusted run-owned Product Alpha runtime/config/dependency tree generated under
  `RUNNER_TEMP` from protected `main` policy;
- bounded model-turn and token allowances.

The retained trusted loopback-broker design owns the actual provider keys and enforces the
transport budget independently of candidate bookkeeping. Candidate code receives broker tokens,
not provider credentials. The single-task canary pins the acceptance run to
`gpt-5.6-luna` with `reasoning_effort=low` at the broker boundary.

For same-repository pull requests covered by the 1C smoke workflow, the ordinary final
Python/1C gates and the single managed-form Luna canary must all pass on the exact candidate HEAD
before merge. The broader five-task realistic scoring harness remains disabled. Golden remains
untouched regardless of realistic results.
