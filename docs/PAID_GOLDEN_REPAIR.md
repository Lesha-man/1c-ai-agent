# Paid Golden repair workflow

This document defines the bounded paid-model feedback loop for Product Alpha Golden tasks.
It complements `docs/PRODUCT_ALPHA_BENCHMARK.md`; it does not weaken the Golden oracle,
fresh-infobase, cleanup, or independent-verification requirements.

## Run modes

Every paid invocation selects its scope explicitly:

- `targeted`: exactly one eligible Golden task. This is the default development/repair mode.
- `regression-subset`: one to four explicit eligible task IDs. It never expands implicitly.
- `full-pack`: all currently supported Golden tasks. This is the only release-benchmark mode.

Unknown task IDs and tasks whose manifest eligibility is not `supported` fail before a model
provider can be called. A targeted or regression run can succeed as a development check, but its
report is never marked as a Product Alpha release PASS.

## Hard paid-model budget

Every live run requires an external `PaidModelBudget`. There is no repository default that turns
an omitted budget into a paid call. The live instrumentation fails closed if no active budget
context exists.

The budget contains five positive integer limits:

- `max_model_turns`: maximum provider dispatches for the whole run;
- `max_input_tokens`: cumulative input-token allowance;
- `max_output_tokens`: cumulative output-token allowance;
- `input_token_allowance_per_call`: conservative input reservation made before every dispatch;
- `output_token_allowance_per_call`: conservative output reservation made before every dispatch.

The benchmark intentionally does not guess provider tokenization. The caller/workflow must choose
per-call reservations that conservatively cover the selected provider/model and prompt envelope.

Before each `ModelGateway.invoke`, the provider-neutral benchmark wrapper reserves one turn plus
the full per-call input/output allowances. If the reservation would exceed any hard limit, the
provider method is not called. The ledger records the prevented call and `budget-exhausted`
becomes a first-class benchmark failure category for the stopped task/run.

After a response, observed input/output usage replaces that call's reservation when those fields
are available. Missing usage keeps the full reservation charged. A cancellation or exception
after dispatch also keeps the full reservation charged. If reported provider usage exceeds the
declared conservative per-call allowance, the ledger fails closed and prevents further calls.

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
Alpha benchmark.

Use `--regression-task <id>` repeatedly for a small explicit regression subset. Use
`--full-pack` only for a deliberate release benchmark; it cannot be combined with task IDs.

## Protected GitHub Actions path

`.github/workflows/targeted-golden.yml` is manual-only and uses the protected
`live-benchmark` Environment. Configure that Environment to allow deployments from `main` only,
and dispatch the workflow definition from `main`; select a same-repository candidate branch with
the `product_ref` input. The workflow itself rejects a non-`main` dispatch. This keeps the
workflow-owned hard ceilings outside the candidate checkout. Its inputs supply the active
allowance, so candidate repository defaults cannot raise those values.

Configure model credentials only as Environment secrets (for example `OPENAI_API_KEY` or
`DEEPSEEK_API_KEY`). Do not put API keys, proxy credentials, or raw proxy URLs in workflow inputs,
runtime JSON, benchmark reports, or artifacts.

The workflow defaults to `targeted`, requires explicit paid-run confirmation, validates the
requested scope, checks the budget against workflow-owned ceilings, then checks out the requested
candidate ref and runs the same CLI. The full pack still requires explicitly selecting
`full-pack`.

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

A provider request that was dispatched but returns no usage is charged at the full reservation.
An interrupted/cancelled in-flight request is treated the same way because billable state is
unknown. No subsequent paid call is allowed once the ledger is exhausted.

Budget exhaustion is separate from model, verification, 1C infrastructure, or documentation
failure. Reports include the stop reason and task ID so a coding agent can distinguish "product
failed" from "the external paid allowance intentionally stopped execution".
