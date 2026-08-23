# Private runner-local CF source

The repository has exactly one realistic 1C configuration source:

- profile: `owner-real-cf`
- runner-local input: `C:\1c-ai-sources\1Cv8.cf`

`fixtures/onec` remains a small deterministic Golden regression fixture. It is not treated as a
realistic configuration source.

The former public `1C-Gitter` source, fetch/provenance pipeline and source-specific task pack are
removed. Realistic validation now starts from the owner CF only.

## Trust boundary

The CF path is fixed by trusted `main` code. No workflow input can select another filesystem path and
no `pull_request` workflow reads the CF. Candidate code is checked out only after trusted code has
created a disposable source copy.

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

## Confidentiality

The CF, its hierarchical dump, raw local benchmark output and local paths are never uploaded as
GitHub artifacts. The paid realistic workflow uploads only a trusted sanitized summary containing:

- source profile and CF SHA-256;
- exact candidate commit;
- aggregate task/pass/performance metrics;
- aggregate paid-budget accounting;
- bounded opaque task IDs/categories for follow-up work.

Source object names, BSL/XML contents, changed/discovered resource paths and the local prepared-run
manifest stay on the self-hosted runner.

## Workflows

`Private CF Source Smoke` validates the source ingestion path from trusted `main`.

`Realistic 1C Paid Benchmark` is also dispatched only from trusted `main`. It requires an exact
candidate SHA, explicit paid-run authorization and bounded model/token limits. The trusted workflow
prepares `owner-real-cf`, checks out the exact candidate, starts the trusted loopback paid-budget
broker, runs the candidate against the disposable source and independently rechecks source/CF
integrity before cleanup.

A task failure is a benchmark result, not automatically an infrastructure failure. Trusted
source/budget/provenance/cleanup failures fail the workflow. Scored task failures are recorded in the
sanitized summary and may create bounded deduplicated follow-up Issues.

## Runner requirements

The self-hosted Windows runner must have:

- `C:\1c-ai-sources\1Cv8.cf`;
- the configured 1C platform installation;
- a runner-local Product Alpha runtime config for the paid benchmark;
- enough free disk for a disposable infobase, full hierarchical dump and per-task copies.

A missing CF is a benchmark-environment/setup failure, not evidence that the agent cannot solve a 1C
task.
