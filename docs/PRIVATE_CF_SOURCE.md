# Private runner-local CF source

This path validates a real owner-provided 1C configuration without committing the configuration or
its file dump to GitHub.

## Trusted profile

The repository currently defines one trusted private source profile:

- profile: `owner-real-cf`
- runner-local input: `C:\1c-ai-sources\1Cv8.cf`

The path is owned by the trusted workflow. `workflow_dispatch` accepts no path input, and the private
workflow never runs for `pull_request`. A candidate branch therefore cannot redirect the workflow to
another runner-local file.

## Safety model

`1Cv8.cf` is read-only input. Every run:

1. verifies the trusted root and CF are ordinary non-reparse filesystem objects;
2. records SHA-256 of the CF;
3. creates a new run-owned file infobase under `RUNNER_TEMP`;
4. loads the CF with Designer `/LoadCfg`;
5. runs `/UpdateDBCfg`;
6. runs authoritative `/CheckConfig -ConfigLogIntegrity -Server`;
7. dumps the effective configuration with `/DumpConfigToFiles -Format Hierarchical`;
8. validates the dump contains real files and no reparse points;
9. verifies the original CF SHA-256 is unchanged;
10. deletes the entire run-owned infobase and source dump.

No production infobase is opened or modified.

The workflow does **not** upload raw 1C logs, the CF, or the dumped configuration source. GitHub
receives only a sanitized step summary containing the profile, CF hash, aggregate dumped file count
and byte count, status, and cleanup result. Object names and source paths are intentionally omitted.

## Running

The workflow is `Private CF Source Smoke`.

It can be started manually only from trusted `main`. It also runs automatically when its own trusted
implementation is merged to `main`, which provides one real-CF acceptance run without exposing the
source to pull-request-controlled workflow code.

The self-hosted runner must have:

- the CF at `C:\1c-ai-sources\1Cv8.cf`;
- 1C platform available through the repository's `ONEC_BIN` configuration;
- enough free disk for a disposable infobase plus a full hierarchical source dump.

A missing local CF is an environment/setup failure, not evidence that the agent cannot solve a 1C
task.

## Relationship to the realistic benchmark

The public `1C-Gitter` benchmark remains the reproducible scored benchmark and is unchanged.

The private CF smoke establishes a confidential source-ingestion path:

`CF -> fresh TEST -> LoadCfg -> UpdateDBCfg -> CheckConfig -> DumpConfigToFiles -> disposable source`

The script also supports a trusted `-PreservePreparedRun` mode for later private task execution.
That mode is **not** used by the smoke workflow. It keeps the run-owned TEST/source only on the
self-hosted runner and writes `private-cf-prepared-local.json` into a caller-owned local diagnostics
directory with the temporary source/infobase paths. The caller must consume and clean that owned run;
the manifest and prepared source must never be uploaded.

A later private task pack or one-off disposable task should use this preparation mode rather than
duplicating CF loading/dumping, and must add task-specific independent acceptance checks before it is
considered a scored realistic task.
