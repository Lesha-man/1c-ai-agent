# Product Alpha Golden benchmark

The Product Alpha Golden benchmark is the explicit paid/networked release-gate run for Issue #33. It runs every currently supported Golden task through the real local Product Alpha composition, a configured real model, official 1C documentation where required, and fresh disposable 1C TEST environments. Ordinary pull-request CI does not run the paid benchmark.

## Prerequisites

Run the benchmark on a Windows host with the repository's supported 1C 8.3.27 platform available. The local runtime configuration must point at the checked-out workspace dependencies used by Product Alpha, including the pinned `1C_mcp` and `cc-1c-skills` materializations, and must select the real model/provider configuration. Keep the provider API key in the environment variable named by the local runtime config; never put it in the checked-in config or benchmark output.

Install the normal development and `1C_mcp` requirements before the run. The tracked repository checkout must be clean so the recorded Git commit describes the code being executed. Ignored local configuration/secrets may remain outside the tracked tree. The output parent directory must already exist, while the output directory itself must be a new path outside the repository tree.

## Command

From the repository root in PowerShell, run:

```powershell
python .\scripts\run-product-alpha-benchmark.py `
  --config .\local-runtime.json `
  --output C:\temp\1c-ai-agent-product-alpha-run `
  --confirm-paid-live-run
```

Use the actual local configuration path rather than `local-runtime.json` if it has another name. The command intentionally refuses to start without `--confirm-paid-live-run` because it performs real model/network calls and real local 1C execution.

For a scored run expected to use a specific repository revision, add the full 40-character commit SHA:

```powershell
python .\scripts\run-product-alpha-benchmark.py `
  --config .\local-runtime.json `
  --output C:\temp\1c-ai-agent-product-alpha-run `
  --product-commit <40-character-expected-head-sha> `
  --confirm-paid-live-run
```

`--product-commit` is an attestation, not an override: the command resolves the actual Git `HEAD`, verifies that tracked files are clean, and refuses the run if the supplied SHA differs. If the option is omitted, the same clean-checkout attestation is performed and the resolved `HEAD` is recorded automatically.

## Run invariants

Each eligible task starts from a newly materialized Golden fixture and receives its own disposable infobase, runtime state, verifier evidence, and cleanup boundary. Do not edit task source, repair the TEST base, change the hidden oracle, or otherwise intervene between task start and its terminal result. A failed task is benchmark evidence and must remain visible rather than being manually repaired or silently retried until a favorable sample appears.

The runner snapshots the protected Golden/fixture source before execution and verifies that it remains intact. Independent verification re-dumps the changed target from the disposable TEST base, checks hidden semantic acceptance, runs Designer validation, and runs Enterprise verification where the task requires it. Documentation-required tasks are additionally graded for accepted official exact-version evidence and structured consumption by the product plan/repair context.

## Output and interpretation

The output root contains `predeclared-thresholds.json` before scored task execution begins, per-task runtime/verifier artifacts, and the final reports:

- `product-alpha-benchmark.json` — machine-readable task records, provenance, metrics, failure categories, aggregate metrics, and every exit gate;
- `product-alpha-benchmark.txt` — the corresponding human-readable summary.

The report records the product commit, platform version, Golden pack/fixture version, non-secret model configuration, pinned skills revision, pinned `1C_mcp` revision, timeout/attempt controls, task outcomes, retries, model/tool usage, change surface, cleanup, and independent verification results.

A non-zero benchmark exit is a truthful release-gate result, not a harness failure by itself. Preserve the report and failed-task artifacts so unsupported capability, planning/discovery, integration/platform, verification, documentation, infrastructure, or cleanup failures can be diagnosed separately. The deliberately small Golden pack may expose a Product Alpha limitation even when the benchmark implementation and mandatory repository CI/real-1C checks are green.

## Repository gates versus the paid benchmark

Pull-request Python CI remains deterministic and does not use a model API key. Changes to the benchmark implementation also trigger the existing Windows `1C Smoke` workflow so the disposable fixture/Designer/Enterprise integration path is verified on the exact PR head without invoking paid model calls.

Run the paid benchmark manually or from an explicitly scheduled environment only when a scored Product Alpha readiness result is desired.
