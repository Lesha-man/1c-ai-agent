# Official 1C CLI / Designer adapter

Issue #20 provides the repository-owned adapter for the small set of official 1C platform operations that are authoritative enough to invoke directly.

## Boundary

`integrations.onec_cli.OneCCliAdapter` implements the `tools.onec.OneCTools` semantic surface, but intentionally declares only these capabilities available:

- `check_configuration` -> `DESIGNER /CheckConfig -ConfigLogIntegrity -Server`;
- `update_database` -> explicit `DESIGNER /UpdateDBCfg` on an adapter configured for a disposable TEST file infobase.

Search/read/write, partial dump/load, and acceptance-test execution remain unavailable here. The adapter does not expose a generic `argv`, `call_tool(name, json)`, shell string, or model-controlled platform switch surface.

## Platform discovery

Product logic does not contain a versioned `C:\Program Files\1cv8\...` path. Resolution order is:

1. explicit trusted application configuration;
2. `ONEC_EXE`;
3. `ONEC_BIN/1cv8.exe`.

If no executable exists, the relevant capabilities are reported unavailable through the #14 contract.

## Process lifecycle

The default runner uses `asyncio.create_subprocess_exec`, never a shell. File-infobase, evidence, and executable paths are individual argv elements, so spaces and Cyrillic characters do not need shell quoting.

Every Designer phase receives run-specific `/Out` and `/DumpResult` paths. The runner waits for the owned process, polls the cancellation token/deadline, and on timeout/cancellation calls `kill()` only on the process it created. It does not enumerate or terminate unrelated 1C sessions.

After process exit the adapter allows a short bounded settle interval for a late `/DumpResult` file. Process stdout/stderr and `/Out` diagnostics are bounded before entering durable tool results; evidence files are retained by path and SHA-256.

## Result normalization

A successful check/update requires all of:

- owned process exit code `0`;
- a present and parseable `/DumpResult`;
- native result `0`;
- persisted `EvidenceKind.NATIVE_RESULT` evidence.

For read-only `check_configuration`, timeout/cancellation/native failures remain non-mutating structured failures.

For `update_database`, any timeout, cancellation, missing/malformed result, nonzero process exit, or nonzero native result **after process start** is returned as `OperationStatus.UNKNOWN` / `FailureKind.UNKNOWN_STATE`, `MutationState.UNKNOWN`, and `Retryability.AFTER_RECONCILIATION`. The caller must recreate or reconcile the disposable infobase before retrying. A pre-start cancellation/timeout remains known non-mutating state.

`UpdateDBCfg` is never called from `check_configuration` or unrelated capabilities. Whether a task needs a database update is a caller/change-classification decision; a successful explicit update records `required_decision=caller; performed=true; succeeded=true` alongside authoritative native evidence.

## Disposable TEST infobases

The update capability is unavailable unless `OneCCliSettings.disposable_test_infobase=True`. Operations also require an existing file infobase containing `1Cv8.1CD`; the adapter does not discover customer/production databases.

The real integration test creates a fresh file infobase under pytest-owned temporary storage, loads `fixtures/onec/TestConfiguration`, invokes adapter `update_database`, verifies it with adapter `check_configuration`, persists native evidence, and removes only that run-specific test directory.

## Validation

Fake-runner tests cover:

- exact allowlisted command construction and Unicode/spaced paths;
- `ONEC_EXE` / `ONEC_BIN` discovery;
- explicit-only `UpdateDBCfg` invocation;
- delayed, missing, malformed, and nonzero `/DumpResult`;
- timeout and cancellation state classification;
- bounded native/process diagnostics.

The Windows `integration and onec` gate exercises real check/update behavior against a fresh disposable fixture infobase.
