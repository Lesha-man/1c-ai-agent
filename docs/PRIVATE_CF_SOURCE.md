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
no `pull_request` workflow reads the CF. Candidate checkout and dependency installation happen
before private-source access. The workflow then loads trusted policy from its exact trusted workflow
SHA; only that trusted policy may prepare or validate runner-local private inputs.

`1Cv8.cf` is read-only input. Trusted preparation:

1. verifies the trusted root and CF are ordinary non-reparse filesystem objects;
2. records SHA-256 of the CF;
3. creates a fresh run-owned file infobase under `RUNNER_TEMP`;
4. loads the CF with Designer `/LoadCfg`;
5. runs `/UpdateDBCfg`;
6. runs `/CheckConfig -Server`;
7. performs `/DumpConfigToFiles -Format Hierarchical` into a run-owned source directory;
8. rejects links/reparse points and empty dumps;
9. verifies the original CF SHA-256 did not change.

The fixed owner CF has a known pre-existing `ConfigLogIntegrity` baseline defect: trusted diagnostic
run `32745472121` reproduced result `101` for `ConfigLogIntegrity` while the independent `Server`
check passed with process/native result `0/0`. Realistic source readiness therefore proves that the
configuration can be loaded, updated, checked for server compatibility and dumped without mutating
the owner source; it does not claim that the pre-existing configuration log is clean. Product Alpha
and Golden paths remain on the strict Product Alpha/Golden `ConfigLogIntegrity + Server` profile.
The baseline-compatible server-only profile is an internal typed runtime override that is accepted
only together with exact provenance `private-profile:owner-real-cf`. A plain `source_origin` string,
even with that exact text, remains strict; runtime JSON does not allow a `configuration_check_profile`
field and therefore cannot select the weaker profile. The non-default policy is included in runtime
identity so resume/recovery cannot silently change check semantics.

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
- aggregate task/pass/performance metrics only after the candidate machine report passes the full
  trusted provenance, shape, exit-code and paid-budget contract;
- aggregate paid-budget accounting when the trusted loopback broker counters are available;
- bounded opaque task IDs/categories for follow-up work only after full report validation;
- bounded trusted-validation stage/code and bounded cleanup/integrity stage/code, so trusted-wrapper
  failures remain actionable even when no candidate report can be trusted.

On a trusted-wrapper failure, unvalidated candidate metrics are emitted as null and follow-up
candidates are empty. Raw exception messages, candidate logs/reports, provider payloads, extension
names, source origins/revisions, fingerprints, source object names, BSL/XML contents,
changed/discovered resource paths and all local prepared manifests are never uploaded and stay on the
self-hosted runner only until owned cleanup removes them.

## Workflows

`Private CF Source Smoke` validates the base source ingestion path from trusted `main`.

`Realistic 1C Paid Benchmark` is dispatched only from trusted `main`. It requires an exact candidate
SHA, explicit paid-run authorization and bounded model/token limits. The trusted workflow checks out
the exact candidate and installs its dependencies before private-source access, prepares
`owner-real-cf`, optionally restores `owner-real-effective-v1` when the fixed owner manifest is
present, materializes the corresponding runtime config, starts the trusted loopback paid-budget
broker, runs the candidate against the disposable source/effective stack and independently rechecks
trusted base-source/CF integrity before cleanup. A separate always-run cleanup barrier reclaims a
preserved prepared run if effective preparation or runtime materialization fails before the broker.

A task failure is a benchmark result, not automatically an infrastructure failure. Trusted
source/budget/provenance/cleanup failures fail the workflow. Once the trusted evidence root has been
initialized, both benchmark results and trusted-wrapper failures produce one bounded sanitized
summary before the workflow exits; absence of that expected artifact is itself fail-closed. Scored
task failures are recorded in the sanitized summary and may create bounded deduplicated follow-up
Issues.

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
