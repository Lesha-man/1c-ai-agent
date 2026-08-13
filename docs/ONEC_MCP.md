# Managed 1C_mcp integration

Issue #19 integrates a reviewed subset of `Adam-Rubinstein/1C_mcp` behind the repository-owned `tools.onec.OneCTools` contract. Native MCP server/tool names, raw JSON calls, customer credentials, and production/work-base policy do not cross the integration boundary.

## Pinned runtime

The upstream source revision is pinned to:

- repository: `Adam-Rubinstein/1C_mcp`
- revision: `a838104bd9ed0083892fc5519d09662b821edeff`
- upstream tree: `77b189154d86994a3e3643ac7805292469319aca`
- license: MIT; the exact upstream `LICENSE` is preserved in every materialization
- MCP Python SDK: `mcp==1.29.0`
- transport: local stdio only

`integrations/onec_mcp/bootstrap.py` downloads the exact revision archive and materializes only the files required by the audited files/dump/load servers plus their shared helpers. Every materialized executable/runtime file must match the repository-owned expected upstream Git blob ID. A revision marker alone is not sufficient: an incomplete, modified, linked/reparse, unexpected, or corrupt cache is rejected rather than repaired or executed.

Materialization rejects `.env` files in the runtime subset. The public adapter also refuses an upstream/package/parent `.env` and runs each MCP child from a dedicated clean working directory. Runtime environment construction is explicit and allowlisted; it does not copy the caller's complete process environment.

## Semantic mapping

The public `OneCMcpTools` adapter exposes only the stable `CapabilityName` operations required by the MVP:

- `search_code` -> audited `files_search`
- `read_text` -> audited `files_read`
- `dump_objects` -> audited targeted `dump_objects`
- `load_changes` -> audited targeted `load_objects`

There is no public `call_tool(name, json)` facility and no way for model/user input to select another MCP server or native tool. Dump/load use repository-owned argument templates, target only the DEV/TEST path, disable repository merge/session management, and keep WORK/production/storage workflows out of scope.

Mutating dump/load capabilities are unavailable unless configuration explicitly identifies a disposable TEST infobase and local 1C executable. A request timeout, cancellation, crash, protocol failure, or native `ok=false` after a mutating request was dispatched is treated conservatively as `UNKNOWN_STATE` with `Retryability.AFTER_RECONCILIATION`. The adapter never blindly retries that operation on the same infobase.

## Diagnostics and evidence

Native output is size-bounded before normalization. Durable evidence contains only repository-approved fields; full infobase paths, credentials, arbitrary native environment values, and raw stderr/error text are not persisted. Safety signals needed for operator reconciliation (`step`, `objectsToGet`, `objectsToCapture`, missing-form/root signals) are preserved in a bounded sanitized form.

Transport/session lifecycle is owned by the integration. The pinned MCP SDK spawns its own stdio child and terminates that owned process tree on normal completion and failure. Adapter shutdown is idempotent; cancellation is propagated after owned transport cleanup.

## Validation

Offline Python coverage uses deterministic fake transports to verify tool allowlisting, TEST mutation gates, path/link safety, malformed and missing native tools, timeout/crash handling, secret redaction, unknown mutation state, cache integrity, and cleanup behavior.

The required real-1C gate runs on the configured Windows 1C runner. It performs:

1. materialize the exact pinned MCP runtime;
2. create a fresh disposable infobase;
3. load `fixtures/onec/TestConfiguration`;
4. mapped targeted dump of a fixture common module;
5. modify only that disposable dump;
6. mapped targeted load through `OneCMcpTools`;
7. dump the same target again through a fresh adapter and verify the marker is present;
8. close adapters and remove the disposable run directory.

The `.github/workflows/onec-smoke.yml` path trigger includes `integrations/onec_mcp/**` and installs `integrations/onec_mcp/requirements.txt` before `pytest -m "integration and onec"`. Exact-head `python-ci-results` and `onec-smoke-results` artifacts are required before the PR can become a merge candidate.
