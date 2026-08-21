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

Each owned `1cv8.exe` phase has an internal timeout (60,000 ms by default). On timeout the harness terminates only the process it started, waits for that PID to exit, records the failure, and then reaches its normal `finally` cleanup. The outer pytest timeout remains only a last-resort harness guard rather than the normal way to stop a hung 1C phase.

`RunRoot` is treated as owned disposable state. A caller-supplied run root must not already exist, must not be a filesystem root, and must have an existing parent. The harness creates that new leaf itself, so recursive cleanup can never intentionally target pre-existing content.

`DiagnosticsDir` must be outside `RunRoot`. The harness rejects equal/nested diagnostic paths before creating the run directory, so cleanup cannot erase the evidence it is required to preserve.

## Diagnostics

The `onec-smoke-results` artifact contains the workflow summary plus fixture evidence, including phase `/Out` logs, `/DumpResult` values, before/after BSL copies, SHA-256 values, cleanup status, and `fixture-timings.json`.

A zero process exit is not accepted by itself: each batch phase must also produce `/DumpResult=0`, the expected target object/module must actually dump, a real `/CheckConfig -ConfigLogIntegrity -Server` must pass, and the final independent re-dump must prove the changed BSL state. This gives stronger authoritative state evidence than relying on localized log text alone.

Real integration coverage also exercises controlled assertion failure, forced owned-process timeout, diagnostic/run-path overlap, pre-existing run-root refusal, and filesystem-root refusal. Failure/timeout cases must preserve diagnostics and remove their run-specific directory; unsafe paths are rejected before mutation.

## Session-owned CI preparation

The full `integration and onec` pytest session may reuse **immutable preparation**, but never a live mutable TEST infobase.

`tests/integration/onec_seed_pool.py` builds run-owned seeds lazily during the current pytest/CI session:

- `onec-empty`: one fresh empty file infobase;
- `onec-loaded`: an exact clone of the empty seed with `fixtures/onec/TestConfiguration` loaded;
- `onec-ready`: an exact clone of the loaded seed after the baseline `UpdateDBCfg`;
- the pinned `cc-1c-skills` + Enterprise web-test runtime prepared by `prepare-enterprise-web-test.ps1`.

Every consumer still receives a distinct directory clone. Before a seed is reused, the harness fingerprints the complete directory tree by relative names and exact file bytes. A missing, changed or uncopyable seed fails closed. A consumer path must be explicitly registered under the current pytest temporary root or the repository-owned `.tmp-integration` test root; the seed helper never deletes that consumer root and removes only clone directories it created.

The seed substitution is intentionally narrow. It applies only to the exact repository fixture and only while the target still matches the preceding immutable seed profile. A generated managed-form/metadata fixture, extension baseline, already-mutated infobase, or any unknown source falls through to the original real `CREATEINFOBASE` / `LoadConfigFromFiles` / `UpdateDBCfg` path. The dedicated fixture-lifecycle tests in `test_onec_fixture.py` are not seed-routed, so create/load/failure/timeout/cleanup acceptance remains real on every full gate.

Enterprise dependencies are also cloned per consuming test. Publication name, port, Apache copy, browser session, infobase and other mutable runtime state remain test-owned; only the expensive pinned dependency preparation is shared immutably within the same CI run.

The session seed root is never a cross-run cache. Pytest teardown re-verifies every seed before deleting the seed root, and a cleanup/verification failure fails the gate. `onec-smoke-results/fixture/seed-session/seed-session-summary.json` records only fingerprints, counts, byte totals and build/clone timings—no customer paths or configuration contents.

The workflow runs the unchanged full real-1C marker set and adds `pytest --durations=10`. `summary.txt` records total integration wall time and the slowest test phases; timing is telemetry only and is never a flaky pass/fail threshold.

## Timing evidence

The first green real-1C run on the configured Windows runner (`onec-ci`, 1C 8.3.27.1644) recorded these batch timings on PR #36 head `310b8ade74d8ae477fe2c9bc83114b06eac0bffb`:

| Phase | Seconds |
| --- | ---: |
| create infobase | 3.042 |
| full fixture load | 4.036 |
| initial `UpdateDBCfg` | 4.045 |
| partial dump before edit | 4.038 |
| partial BSL load | 4.036 |
| `/CheckConfig -ConfigLogIntegrity -Server` | 4.060 |
| partial re-dump | 4.057 |
| **batch total** | **27.314** |

These are bootstrap observations, not timeout guarantees. Later retry/deadline policies should use current `fixture/fixture-timings.json` artifacts and leave margin for runner/platform variance.
