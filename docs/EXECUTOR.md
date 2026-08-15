# Executor boundary

Execution is mechanical and repository-owned. The model never receives a generic `call_tool(name, json)` mutation seam. Product Alpha currently has two supported execution paths: bounded BSL source edits and one deliberately narrow typed metadata operation.

## Code execution

`CodeExecutor` applies only plan-authorized existing BSL `SourceEdit` values whose expected SHA matches the attempt snapshot. It records before/after hashes and a bounded diff, loads the changed resources through `OneCTools`, and leaves acceptance verification to `AcceptanceVerifier`.

A code edit cannot escape the plan resource set, silently mutate another workspace path, or claim platform completion from an editor/load return code.

## Typed metadata execution

`MetadataPlanExecutor` accepts only a metadata plan containing exactly one typed repository-owned `add_attribute` request. `MetadataExecutor` then performs the following sequence on the existing resolved target:

1. Create the task/attempt baselines.
2. Targeted `dump_objects` for the exact configuration target.
3. Before accepting that dump as the editable baseline, prove that the returned paths and the actual workspace delta contain only the requested metadata root/subtree.
4. Invoke the pinned metadata editor for the typed request. The integration re-attests the editor script identity/SHA immediately before use, rejects duplicates/unsupported types, requires one exact scalar type, and rejects collateral changes to existing metadata in the same XML.
5. Re-read the edited source and bind the editor receipt to the snapshotted before SHA and actual after SHA.
6. Require the workspace diff to contain only the exact requested object source.
7. Partial `load_changes` for the plan-authorized target/path.
8. Run the authoritative Designer/configuration check.
9. Classify the structural diff through the existing mutation/update policy and require the database update decision for metadata.
10. Run `UpdateDBCfg` only through that policy.
11. Perform a fresh targeted re-dump from the disposable TEST infobase.
12. Run typed semantic attestation on that fresh source and prove the requested target, attribute and exact scalar type exist.
13. Re-read the final workspace root, bind it to the attested SHA, recompute the authoritative final diff after the re-dump, and persist final source/diff evidence.
14. Only then finish the attempt and enter normal acceptance verification.

`UpdateDBCfg`, a successful load, an editor exit code, or a stale pre-update diff is never completion evidence by itself.

## Pinned editor integrity

The `cc-1c-skills` integration owns provider-specific details. The editor script must remain a real regular file with the same materialized file identity and SHA-256. Capability probing, mutation launch, and semantic attestation fail closed if the pinned script changes after construction. Agent/planner layers receive only an opaque repository-owned tool attestation rather than provider repository/skill/script identity.

## Metadata semantic safety

The initial supported operation is adding one simple attribute/requisite to an existing supported object. String, Number and Boolean are exact scalar types: a composite type that merely contains the requested scalar is not accepted. Postflight structural comparison removes the one requested new top-level attribute from the result and requires the rest of the metadata tree to remain semantically unchanged, so unrelated property/reordering/content changes are rejected before load.

## Failure and retry

Every tool/mutation step records durable structured evidence. Metadata authoring also records a normalized `ToolOutcome` with status, mutation state, failure class and retryability so the existing #27 repair policy can reason about it.

- Unknown mutation state is never blindly replayed. It requires the configured disposable-fixture reconciliation/recreation path before another attempt.
- A deterministic semantic or scope failure is not retried as a transient runtime error.
- A `Retryability.SAFE` metadata runtime failure is eligible for one bounded deterministic execution retry when its mutation state proves no duplicate mutation can occur. The retry reuses the same typed plan request and does not ask the model to invent XML or a generic source edit. An identical repeated failure signature stops rather than looping.
- A failed post-update semantic attestation is blocking and cannot fall through into normal acceptance verification.

`RepairOrchestrator` selects `CodeExecutor` for code plans and the injected `MetadataPlanExecutor` for typed metadata plans. Metadata plans cannot carry generic `SourceEdit` corrections. Existing attempt/time/model-turn bounds, cancellation handling and unknown-state reconciliation remain authoritative.

## Final evidence

Returned `ExecutionResult.diff`, source mutation hashes, attempt `changed_resources`, and persisted final diff/source evidence describe the post-update fresh re-dumped workspace state, not the pre-update authored copy. `AcceptanceVerifier` separately records criterion-bound acceptance evidence and is the only path to `COMPLETED`.

## Safety boundary

Real metadata mutation is exercised only on disposable TEST fixture infobases. Production/customer bases, free-form model-authored 1C XML, arbitrary provider SDK calls, and unmanaged full-configuration mutation are outside this executor boundary.
