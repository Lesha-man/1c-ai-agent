# Product Alpha Golden benchmark

The Product Alpha Golden benchmark is the explicit paid/networked release-gate run for Issue #33.
It runs the real local Product Alpha composition with a configured real model, official 1C
documentation where required, and fresh disposable 1C TEST environments. Ordinary pull-request CI
does not run paid model calls.

Issue #64 adds explicit task selection and hard pre-dispatch paid-model budgets. See
`docs/PAID_GOLDEN_REPAIR.md` for the bounded development/repair loop and protected workflow.

## Prerequisites

Run the benchmark on a Windows host with the repository's supported 1C 8.3.27 platform available.
The local runtime configuration must point at the checked-out workspace dependencies used by
Product Alpha, including the pinned `1C_mcp` and `cc-1c-skills` materializations, and must select
the real model/provider configuration.

Keep provider API keys in environment variables named by the local runtime config; never put keys,
proxy credentials, or raw proxy URLs in checked-in config or benchmark output.

Install the normal development and `1C_mcp` requirements before the run. The tracked checkout must
be clean so the recorded Git commit describes the executed code. The output parent directory must
already exist, while the output directory itself must be a new path outside the repository tree.

## Explicit release benchmark

A complete scored Product Alpha release run must say `--full-pack` and must supply an externally
authorized hard paid-model budget. Example:

```powershell
python .\scripts\run-product-alpha-benchmark.py `
  --config .\local-runtime.json `
  --output C:\temp\1c-ai-agent-product-alpha-run `
  --full-pack `
  --max-model-turns 32 `
  --max-paid-input-tokens 1200000 `
  --max-paid-output-tokens 240000 `
  --input-token-allowance-per-call 75000 `
  --output-token-allowance-per-call 16000 `
  --confirm-paid-live-run
```

The numbers above are examples, not repository-owned spending authority. The owner/workflow chooses
the active allowance for the provider/model being evaluated. The per-call allowances must be
conservative: they are reserved before every provider dispatch.

For a scored run expected to use a specific repository revision, also pass the full SHA:

```text
--product-commit <40-character-expected-head-sha>
```

`--product-commit` is an attestation, not an override. The command resolves the actual `HEAD`,
verifies the tracked checkout, and refuses the run if the supplied SHA differs.

For development, prefer `--task <eligible-task-id>` rather than `--full-pack`. Targeted and small
explicit regression-subset runs are not release benchmarks even when every selected task passes.

## Paid budget invariant

There is no unbounded fallback. The live model instrumentation requires an active external budget
and checks it before every provider-neutral `ModelGateway.invoke`.

Each call reserves one model turn plus the configured conservative input/output per-call
allowances. If that reservation would exceed the cumulative turn/input/output limits, the provider
method is not called. Missing provider usage after a dispatched request leaves the full reservation
charged. If reported usage exceeds a declared conservative per-call reservation, the run fails
closed and prevents further paid dispatches.

The CLI prints the effective non-secret budget before the run. The benchmark writes
`predeclared-paid-budget.json` before the first model call and records final budget consumption,
prevented calls, stop task/reason, run mode, requested task IDs, and release eligibility in the
machine report.

## Run invariants

Each selected task starts from a newly materialized Golden fixture and receives its own disposable
infobase, runtime state, verifier evidence, and cleanup boundary. Do not edit task source, repair
the TEST base, change the hidden oracle, or otherwise intervene between task start and its terminal
result.

The runner snapshots protected Golden/fixture source and verifies that it remains intact.
Independent verification re-dumps the changed target from the disposable TEST base, checks hidden
semantic acceptance, runs Designer validation, and runs Enterprise verification where required.
Documentation-required tasks are additionally graded for accepted exact-version evidence and
structured consumption by the product plan/repair context.

## Output and interpretation

The output root contains predeclared policy files, per-task runtime/verifier artifacts, and:

- `product-alpha-benchmark.json` — machine-readable provenance, selected run policy, paid budget,
  task records, aggregate metrics, failure categories, and exit gates;
- `product-alpha-benchmark.txt` — human-readable run mode/budget summary followed by task/gate
  results.

A targeted or regression-subset command can exit successfully when its selected tasks are
independently verified and its paid budget is not exhausted, but the report remains ineligible for
Product Alpha release PASS. Only an explicit, complete, non-budget-exhausted `full-pack` run can
satisfy the release gate.

A non-zero result is evidence, not permission to weaken the oracle. Preserve the report and failed
task artifacts so budget exhaustion, model/planning, discovery, integration/platform,
verification, documentation, infrastructure, and cleanup failures remain distinguishable.

## Protected execution

Use `.github/workflows/targeted-golden.yml` for owner-approved paid execution. Configure its
`live-benchmark` Environment to permit deployments from `main` only and keep provider keys there.
Dispatch the workflow definition from `main`, then select a same-repository candidate branch
through its `product_ref` input. The workflow validates owner-controlled absolute budget ceilings
before candidate checkout.

Pull-request Python CI remains deterministic and free of model API calls. Changes to benchmark code
continue to trigger the existing Windows `1C Smoke` workflow so the fixture/Designer/Enterprise
path is verified on the exact PR head without paying a model provider.
