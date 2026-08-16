# Paid Golden repair workflow

This document defines the bounded paid-model feedback loop for Product Alpha Golden tasks.
It complements `docs/PRODUCT_ALPHA_BENCHMARK.md`; it does not weaken the Golden oracle,
fresh-infobase, cleanup, protected-repository, unrelated-change, or independent-verification
requirements.

## Run modes

Every paid invocation selects its scope explicitly:

- `targeted`: exactly one eligible Golden task. This is the default development/repair mode.
- `regression-subset`: one to four explicit eligible task IDs. It never expands implicitly.
- `full-pack`: all currently supported Golden tasks. This is the only release-benchmark mode.

Unknown task IDs and tasks whose manifest eligibility is not `supported` fail before a model
provider can be called. A targeted or regression run can succeed as a development check only when
its applicable cleanup, protected-repository, human-intervention, unrelated-change, and paid-budget
safety gates pass. Its report is never marked as a Product Alpha release PASS.

## Hard paid-model budget

Every paid invocation through `run_budgeted_product_alpha_benchmark` requires an external
`PaidModelBudget`. There is no repository default that turns an omitted allowance into a paid
call. The older owner-controlled `run_product_alpha_benchmark()` entry point remains observational
for compatibility; it is not the protected paid-run entry point and does not silently invent a
budget.

The budget contains five positive integer limits:

- `max_model_turns`: maximum provider transport dispatches for the whole run;
- `max_input_tokens`: cumulative input-token allowance;
- `max_output_tokens`: cumulative output-token allowance;
- `input_token_allowance_per_call`: conservative input reservation for each dispatch;
- `output_token_allowance_per_call`: conservative output reservation for each dispatch.

The benchmark intentionally does not guess provider tokenization. The caller/workflow must choose
per-call reservations that conservatively cover the selected provider/model and prompt envelope.

Before each paid `ModelGateway.invoke`, the provider-neutral benchmark wrapper reserves one turn
plus the full per-call input/output allowances. If the reservation would exceed any hard limit,
the provider method is not called. Paid instrumentation disables the OpenAI/DeepSeek adapter's
internal transport retry loop, so one gateway reservation cannot expand into multiple billable
transport attempts. Product-level retries still make a fresh reservation on every later model
invocation.

After a response, observed input/output usage replaces that call's local reservation when those
fields are available. Missing usage keeps the full reservation charged. A cancellation or
exception after dispatch also keeps the full reservation charged. If reported provider usage
exceeds the declared conservative per-call allowance, the local ledger fails closed and prevents
further calls.

The machine report stores the effective run mode, requested task IDs, release eligibility, budget
limits, dispatched/prevented calls, charged tokens, observed usage, and any stop reason under
`controls`. The human-readable report prints the same non-secret budget summary first.
`predeclared-paid-budget.json` is written before the first model call.

## Local targeted example

```powershell
python scripts/run-product-alpha-benchmark.py `
  --config runtime.local.json `
  --output C:\temp\golden-targeted-001 `
  --task metadata-simple-attribute `
  --max-model-turns 4 `
  --max-paid-input-tokens 150000 `
  --max-paid-output-tokens 30000 `
  --input-token-allowance-per-call 75000 `
  --output-token-allowance-per-call 16000 `
  --confirm-paid-live-run
```

The output path must be fresh and outside the repository, as required by the underlying Product
Alpha benchmark. Use `--regression-task <id>` repeatedly for a small explicit regression subset.
Use `--full-pack` only for a deliberate release benchmark; it cannot be combined with task IDs.

A local invocation is owner-controlled: the in-process ledger plus disabled adapter transport
retries enforce its declared allowance. The stronger credential-isolation boundary below is used
by the protected GitHub workflow when candidate code is being evaluated.

## Protected GitHub Actions path

`.github/workflows/targeted-golden.yml` is manual-only and uses the protected `live-benchmark`
Environment. Configure that Environment to allow deployments from `main` only, and dispatch the
workflow definition from `main`; select a same-repository candidate branch with the `product_ref`
input. The workflow rejects a non-`main` dispatch and resolves the candidate branch tip before any
candidate code executes.

The protected workflow checks out its exact `${{ github.sha }}` separately as `.trusted-policy`.
Before checking out or installing candidate code, that trusted revision starts
`scripts/ci/paid_model_budget_proxy.py` on an authenticated `127.0.0.1` endpoint. Real
`OPENAI_API_KEY`/`DEEPSEEK_API_KEY` Environment secrets are supplied only to that broker-start
step and are removed from the launching process immediately after the broker inherits them.
Candidate installation and execution never receive the real provider credentials.

The candidate receives only a random local broker token as its provider API key plus
`ONEC_PAID_MODEL_BROKER_URL`. Paid instrumentation routes supported provider clients through that
loopback endpoint. If candidate code accidentally or deliberately ignores the route and calls a
public provider directly, it has only the non-provider local token, so the request cannot spend
the protected provider account.

The trusted broker is a second, candidate-independent budget authority. It reserves before every
actual upstream HTTP dispatch, rejects provider-requested output limits above the configured
per-call allowance, and charges a conservative input reservation equal to at least the declared
per-call allowance and at least the bounded request-body size plus overhead. A failed or
indeterminate upstream request remains fully charged. The broker has fixed provider destinations,
does not proxy arbitrary URLs, and self-terminates no later than the workflow's two-hour lifetime.

After candidate execution, the trusted workflow queries the broker before stopping its exact
owned process, writes `trusted-paid-budget-proxy.json`, checks its limits and charged totals against
the workflow inputs, and compares the candidate-reported model dispatch count with the trusted
provider-transport count. The candidate report remains useful telemetry; the broker is the hard
credential/budget boundary.

All workflow string inputs are passed to PowerShell through environment variables or action
inputs, not interpolated into executable PowerShell source. In particular, `task_ids` is read from
`$env:TASK_IDS`, so task text cannot inject commands into the persistent self-hosted runner.

## Coding-agent repair loop

After a real-model Golden failure:

1. Read the exact failed-task benchmark artifacts and classify the root cause.
2. Change the smallest general repository behavior justified by that evidence. Stage prompts may
   change only when evidence identifies instruction behavior as the defect.
3. Add or update deterministic regression coverage for the generalized defect where practical.
4. Run all applicable free Python checks and real-1C non-model verification before another paid
   call.
5. Rerun only the failed Golden task with an owner-supplied hard budget.
6. Use at most two paid targeted reruns in one repair cycle unless the owner explicitly supplies a
   new allowance.
7. Stop on PASS, repeated equivalent failure, a non-prompt root cause, or budget exhaustion.
8. Preserve the failed artifacts. Do not edit the Golden task/oracle or production code by hidden
   task ID/literal merely to turn the result green.

A targeted PASS is development evidence, not a release result. A later owner-authorized full-pack
run is still required for the Product Alpha release gate.

## Failure and interruption semantics

A provider request that was dispatched but returns no usage is charged at the full local
reservation. An interrupted/cancelled in-flight request is treated the same way because billable
state is unknown. In the protected workflow the trusted broker independently charges the full
transport reservation before forwarding, so provider failures, candidate reporting changes, or
candidate-side retry logic cannot refund or enlarge the external allowance.

Budget exhaustion is separate from model, verification, 1C infrastructure, documentation,
cleanup, protection, or unrelated-change failure. Reports include the stop reason and task ID so a
coding agent can distinguish "product failed" from "the external paid allowance intentionally
stopped execution".
