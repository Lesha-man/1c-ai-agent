# Realistic owner-CF benchmark

Issue #34 is a separate post-Alpha benchmark. It does not change the Golden pack,
Golden thresholds, or Product Alpha release semantics.

## Source and trust boundary

The only realistic source is the owner-controlled profile `owner-real-cf`. The fixed
runner-local CF path and the code that reads it live in the protected `main` workflow,
not in candidate code. The trusted workflow:

1. hashes the owner CF;
2. creates a fresh disposable TEST infobase;
3. loads the CF, updates the database configuration, checks it with Designer, and
   dumps a hierarchical source tree under `RUNNER_TEMP`;
4. checks out and installs the exact candidate SHA before private-source access;
5. starts the trusted paid-model budget broker;
6. invokes the candidate benchmark with only the prepared source directory plus
   trusted `ONEC_REALISTIC_SOURCE_PROFILE`, `ONEC_REALISTIC_CF_SHA256`, and exact
   product-SHA attestations;
7. verifies the source/CF again and deletes all private run state.

The candidate never chooses the CF path and never uploads CF bytes or dumped source.
Only `profile + cf_sha256` are accepted as source identity in the machine report.

## Runtime-derived scored tasks

No configuration object names, source manifest, or task pack are committed for the
private source. `tests/realistic/private_tasks.py` derives six deterministic repairs
from the prepared hierarchical tree at run time:

- localized user-facing BSL text corruption;
- inverted boundary/business-rule comparison;
- premature return in a shared common module;
- premature return in a managed-form module;
- metadata synonym corruption;
- ambiguous duplicate-procedure target.

The task IDs are stable opaque IDs. Object names and paths exist only inside
runner-local task state/raw reports and are never copied to the GitHub artifact.

Each task starts from a fresh copy of the pristine prepared source. The harness applies
one deterministic, syntactically loadable seed mutation, runs Product Alpha in
`ChangeMode.DIRECT`, and grades the result against the byte-hash oracle of the complete
pristine source tree. The task bootstrap itself must create and update a fresh TEST
infobase before Product Alpha can act. A successful edit/load exit code is not
sufficient.

## Verification

Every scored task requires all of the following:

- Product Alpha reaches `completed` without a runtime blocker;
- the complete workspace tree exactly matches the pristine private-source oracle;
- an independent targeted dump from the task TEST infobase exactly matches the
  corresponding pristine metadata object;
- an independent Designer configuration check succeeds against that same task TEST
  infobase;
- protected repository paths remain unchanged;
- provider/session and run-owned state cleanup succeed.

The harness also runs a fresh-source preflight before scoring any task. All task
workspaces/infobases are disposable.

## Metrics and failure categories

The realistic report reuses the Product Alpha benchmark telemetry model and adds
realistic discovery/change-surface metrics:

- planner/model turns and token usage;
- discovery candidates, selected resources, snippets, context bytes/tokens, truncation;
- dump/load/Designer/database/Enterprise operation counts and timings;
- full-configuration round trips;
- wall time, attempts/retries, unrelated changes, cleanup, and independent verification;
- performance-cliff flags.

Failures are classified into the bounded trusted set used by the protected workflow:
`product-bug`, `unsupported-breadth`, `safety-boundary`, `needs-human`,
`upstream-tool`, and `benchmark-environment`.

Scored task failures are benchmark results. The trusted wrapper publishes only a
sanitized summary with the private profile/hash, exact product SHA, aggregate metrics,
budget state, and opaque follow-up task IDs/categories. Raw reports and source-aware
diagnostics remain runner-local and are deleted.

## Paid execution

The protected workflow is `.github/workflows/realistic-benchmark.yml` on `main`.
It requires:

- a full exact candidate `product_ref`;
- explicit paid-run authorization;
- a trusted run-owned Product Alpha runtime/config/dependency tree generated under
  `RUNNER_TEMP` from protected `main` policy;
- bounded model-turn and token allowances.

The trusted loopback broker owns the actual provider keys and enforces the transport
budget independently of candidate bookkeeping. Candidate code receives broker tokens,
not provider credentials. The protected workflow pins the acceptance run to
`gpt-5.6-terra` with `reasoning_effort=high` at the broker boundary.

A merge candidate for Issue #34 must have ordinary exact-HEAD Python/1C gates green
and then an owner-authorized protected realistic run on that same SHA with at least
five scored tasks. Golden remains untouched regardless of realistic results.
