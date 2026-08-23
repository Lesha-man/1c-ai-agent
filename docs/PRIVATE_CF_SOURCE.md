# Private runner-local CF source

The repository has exactly one realistic base 1C configuration source:

- base profile: `owner-real-cf`
- runner-local input: `C:\1c-ai-sources\1Cv8.cf`

`fixtures/onec` remains a small deterministic Golden regression fixture. It is not treated as a
realistic configuration source.

The former public `1C-Gitter` source, fetch/provenance pipeline and source-specific task pack are
removed. Realistic validation starts from the owner CF and may add a separately trusted immutable
extension stack as described below.

## Trust boundary

The CF path is fixed by trusted `main` code. No workflow input can select another filesystem path and
no `pull_request` workflow reads the CF. Candidate checkout/dependency preparation happens before
private-source access; the workflow then loads trusted policy from the protected default-branch SHA,
and only that trusted policy may prepare or validate runner-local private inputs.

`1Cv8.cf` is read-only input. Trusted preparation:

1. verifies the trusted root and CF are ordinary non-reparse filesystem objects;
2. records SHA-256 of the CF;
3. creates a fresh run-owned file infobase under `RUNNER_TEMP`;
4. loads the CF with Designer `/LoadCfg`;
5. runs `/UpdateDBCfg`;
6. runs `/CheckConfig -ConfigLogIntegrity -Server`;
7. performs `/DumpConfigToFiles -Format Hierarchical` into a run-owned source directory;
8. rejects links/reparse points and empty dumps;
9. verifies the original CF SHA-256 did not change.

The standalone `Private CF Source Smoke` always deletes the prepared TEST/source immediately. The
protected realistic benchmark uses `-PreservePreparedRun` only long enough to run the exact candidate
against copies derived from that source, then trusted cleanup deletes the prepared TEST/source.

No production infobase is opened or modified.

### Optional effective-configuration profile

The paid realistic path is also capable of reconstructing an immutable pre-existing extension stack.
There is no workflow path input for this feature. Trusted `main` recognizes only:

- effective profile: `owner-real-effective-v1`;
- owner manifest: `C:\1c-ai-sources\effective-extensions.json`;
- private extension sources below `C:\1c-ai-sources\extensions`.

If the fixed manifest is absent, the benchmark remains the existing base-only `owner-real-cf` path.
If the fixed path exists, it must be a real file with the trusted schema/profile and a bounded list of
active, safe-mode extensions. Every entry has a sanitized name/provenance identity and exact SHA-256
source-tree fingerprint. Provenance is a bounded opaque identifier made only from letters, digits,
`.`, `_`, `:`, `+` and `-`; filesystem paths, URLs and credential-bearing user-info syntax are
rejected. Private source roots must be real, non-overlapping descendants of the fixed extension root;
links/reparse points, duplicate names, unsupported attachment state, malformed identity, drift or
fingerprint mismatch fail closed.

Trusted preparation copies each extension into the already owned prepared run, then performs
authoritative Designer `LoadConfigFromFiles -Extension`, `CheckConfig`, `UpdateDBCfg` and a final
`CheckConfig` in deterministic order. The original private extension trees are fingerprinted before
and after preparation and are never modified. Only after those phases succeed does trusted policy
write a local sidecar containing run-owned extension roots plus sanitized provenance/fingerprints.
The base private-CF manifest stays schema-v1, so the existing cleanup ownership contract is unchanged.

`private_effective_runtime.py` then binds that local sidecar into a schema-v4 Product Alpha runtime
config and independently validates the exact run-owned extension set before the candidate benchmark
starts. Trusted Python bootstrap/runtime helpers run with `-S` and attest the concrete trusted
modules they import after candidate dependency preparation. Runtime validation also rejects any
pre-existing extension source that overlaps the MCP or skills dependency roots. Candidate code
receives the run-owned base/source inputs and runtime config, never the fixed owner manifest or
original private extension paths.

## Confidentiality

The CF, its hierarchical dump, extension source trees, raw local benchmark output and local paths are
never uploaded as GitHub artifacts. The paid realistic workflow uploads only a trusted sanitized
summary containing:

- base source profile and CF SHA-256;
- effective profile (`base-only` or `owner-real-effective-v1`) and extension count only, captured
  immediately after trusted sidecar validation so later private-state cleanup cannot erase it;
- exact candidate commit;
- aggregate task/pass/performance metrics;
- aggregate paid-budget accounting;
- bounded opaque task IDs/categories for follow-up work.

Extension names, source origins/revisions, fingerprints, source object names, BSL/XML contents,
changed/discovered resource paths and all local prepared manifests stay on the self-hosted runner.

## Workflows

`Private CF Source Smoke` validates the base source ingestion path from trusted `main`.

### Agent-triggerable unpaid realistic preflight

Before an explicitly authorized paid benchmark, an owner PR comment can request the trusted unpaid
preflight for the PR's exact current head:

```text
/realistic-preflight <lowercase-full-40-hex-PR-head>
```

The `issue_comment` workflow is loaded from the default branch. It rejects non-PR issues, forks,
non-owner commenters, malformed/stale SHAs and closed PRs before any self-hosted/private-source job
can start. The authorization job immediately posts the workflow run URL back to the PR so a coding
agent can inspect the exact run even when Actions run-list discovery is unavailable.

The Windows job mirrors the non-paid portion of the protected realistic benchmark: exact candidate
checkout and dependency preparation happen before private-source access, trusted policy/runtime
materialization comes from the default-branch workflow SHA, and the PR head is re-read immediately
before private-source access so a queued run cannot silently validate a stale candidate. The report
job re-reads the PR once more before publishing success, so a head change during the long 1C
preparation also invalidates the result. Known provider/broker credential environment variables are
explicitly cleared on this unpaid job, including ambient self-hosted-runner values. `owner-real-cf`
is then loaded into a fresh disposable TEST, updated, checked and dumped hierarchically. A trusted
validator rechecks the prepared manifest, source/infobase containment, owner-CF hash and source-tree
integrity, then removes the prepared TEST/source. Runtime and local diagnostics cleanup are also
run-owned and fail closed.

The unpaid preflight deliberately remains base-only. It has no provider secrets, does not start the
paid-budget broker and cannot execute the candidate realistic model loop. It reports only the exact
candidate SHA, pass/fail, a bounded safe phase/category and its run URL to the PR. Paid model
execution and effective-stack scoring remain a separate explicit `Realistic 1C Paid Benchmark`
dispatch with `confirm_paid_live_run=true`.

`Realistic 1C Paid Benchmark` is dispatched only from trusted `main`. It requires an exact candidate
SHA, explicit paid-run authorization and bounded model/token limits. The trusted workflow prepares
`owner-real-cf`, optionally restores `owner-real-effective-v1` when the fixed owner manifest is
present, materializes the corresponding runtime config, starts the trusted loopback paid-budget
broker, runs the candidate against the disposable source/effective stack and independently rechecks
trusted base-source/CF integrity before cleanup. A separate always-run cleanup barrier reclaims a
preserved prepared run if effective preparation or runtime materialization fails before the broker.

A task failure is a benchmark result, not automatically an infrastructure failure. Trusted
source/budget/provenance/cleanup failures fail the workflow. Scored task failures are recorded in the
sanitized summary and may create bounded deduplicated follow-up Issues.

## Runner requirements

The self-hosted Windows runner must have:

- `C:\1c-ai-sources\1Cv8.cf`;
- the configured 1C platform installation;
- a runner-local Product Alpha runtime config for the paid benchmark;
- enough free disk for a disposable infobase, full hierarchical dump, extension copies and per-task
  copies.

For effective-stack scoring it additionally needs the fixed
`C:\1c-ai-sources\effective-extensions.json` and the referenced immutable sources under
`C:\1c-ai-sources\extensions`. If that fixed manifest is present but malformed, unsafe or stale, the
paid benchmark fails as a benchmark-environment/setup error; it never silently drops an extension.

A missing base CF is a benchmark-environment/setup failure, not evidence that the agent cannot solve
a 1C task.
