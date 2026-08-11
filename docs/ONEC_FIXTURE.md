# Deterministic 1C fixture integration

Issue #1 establishes the repository-controlled fixture and the real Windows/1C round-trip used by later adapters.

## Fixture

Source of truth: `fixtures/onec/TestConfiguration/`.

The configuration is deliberately small and uses `CommonModule.М` as the deterministic mutation target. The checked-in module contains `Возврат "baseline";`; CI edits only a run-specific dumped copy to `"changed"`.

The XML scaffold is derived from the tested `cc-1c-skills` fixture at commit `fddaca37e7ca1054be980e7438f2f71330540fd3`. The partial dump/load command shapes were cross-checked against `Adam-Rubinstein/1C_mcp` commit `a838104bd9ed0083892fc5519d09662b821edeff` and official 1C Designer batch commands. No upstream runtime code is imported by this bootstrap harness.

## Real lifecycle

`scripts/ci/test-onec-fixture.ps1` executes:

1. create a new run-specific file infobase;
2. full-load the repository fixture;
3. update the database configuration once for initial fixture materialization;
4. partially dump `CommonModule.М`;
5. assert the baseline BSL marker and record its SHA-256;
6. edit only the dumped BSL copy;
7. partially load that BSL file;
8. run `/CheckConfig -ConfigLogIntegrity -Server`;
9. re-dump the module and verify the authoritative changed marker/hash;
10. remove the entire run-specific infobase/work directory in `finally`.

The source fixture itself is never mutated.

The PowerShell harness intentionally keeps its own source ASCII-only for Windows PowerShell 5.1 compatibility. Unicode fixture/object names are constructed at runtime, while the fixture XML/BSL files remain normal UTF-8 source files.

## Diagnostics

The `onec-smoke-results` artifact contains the workflow summary plus fixture evidence, including phase `/Out` logs, `/DumpResult` values, before/after BSL copies, SHA-256 values, cleanup status, and `fixture-timings.json`.

A zero process exit is not accepted by itself: each batch phase must also produce `/DumpResult=0`, the expected target object/module must actually dump, a real `/CheckConfig -ConfigLogIntegrity -Server` must pass, and the final independent re-dump must prove the changed BSL state. This gives stronger authoritative state evidence than relying on localized log text alone.

## Timing evidence

Observed phase timings are intentionally emitted by the exact real-1C run rather than guessed in documentation. Use `fixture/fixture-timings.json` from the current PR/head artifact when sizing later retry/deadline policies. Once the first exact-head run is green, its observed values should be recorded here as the bootstrap reference while retaining the artifact as authoritative evidence.
