# Local Product Alpha runtime

Issue #28 exposes the repository's autonomous loop as a durable local CLI. The shell is for one developer-controlled task against a disposable TEST infobase; it does not discover or operate on production/customer databases.

## Prerequisites

- Python environment installed from the repository requirements.
- A Windows 1C:Enterprise platform installation. Set `ONEC_EXE` to `1cv8.exe` or `ONEC_BIN` to its `bin` directory when it is not otherwise discoverable.
- The pinned `1C_mcp` and `cc-1c-skills` revisions materialized in directories referenced by the config.
- A mutable source workspace containing the 1C configuration files to inspect/change.
- The OpenAI credential in the environment variable named by `api_key_env` (the checked-in example uses `OPENAI_API_KEY`). Never put the key in the JSON config.

Copy `runtime.local.example.json` to the ignored `runtime.local.json` and update only non-secret paths/model policy. The default example stores durable tasks under the already ignored `onec-runs/` path.

## OpenAI-only proxy

When the selected runtime provider is OpenAI, set one complete HTTP or HTTPS proxy URL in `OPENAI_PROXY_URL` before starting the CLI:

```powershell
$env:OPENAI_PROXY_URL="http://user:password@proxy.example.com:8080"
python cli.py "Fix the calculation" --config runtime.local.json
```

A TLS proxy endpoint is configured the same way:

```powershell
$env:OPENAI_PROXY_URL="https://user:password@proxy.example.com:8443"
```

No proxy field is required or accepted in `runtime.local.json`. Proxy authentication stays inside the environment-variable value; percent-encode reserved characters in the username/password before placing them in the URL. An unauthenticated URL such as `http://proxy.example.com:8080` is also valid.

`OPENAI_PROXY_URL` is owned only by the OpenAI integration. It does not reconfigure process-wide `HTTP_PROXY`, `HTTPS_PROXY`, or `ALL_PROXY`, and it does not route `1C_mcp`, Designer, Enterprise, official-documentation traffic, or another model provider through the OpenAI proxy. Future direct providers must remain direct unless their own provider policy explicitly binds a proxy.

If `OPENAI_PROXY_URL` is present but empty, malformed, uses a non-HTTP(S) scheme, or cannot be applied to the pinned OpenAI SDK client, runtime construction fails before the first OpenAI model request. The raw proxy URL and proxy credentials are not copied into runtime config, task state, runtime identity, evidence, model provenance, final reports, or normalized provider error messages. If the variable is absent, the existing OpenAI client construction path is unchanged.

## Start one task

```powershell
python cli.py "Add the requested validation to the discovered 1C module" --config runtime.local.json
```

Useful explicit overrides are available without changing the file:

```powershell
python cli.py "Fix the calculation" --config runtime.local.json --workspace-root .\workspace --task-root .\onec-runs --model gpt-5.1 --max-attempts 3 --model-timeout 120 --operation-timeout 180 --max-cycles 4
```

Use `--json` when stdout must contain only the machine-readable final report. Concise lifecycle progress is written to stderr and never prints raw prompts, credentials, hidden reasoning, or unbounded native output. Invalid CLI syntax/typed values are configuration errors (`5`), not task failures (`2`).

## Resume

Each task receives a unique ID. Resume either by that ID under the configured task root or by the exact task directory:

```powershell
python cli.py --resume <task-id> --config runtime.local.json
python cli.py --resume C:\path\to\onec-runs\<task-id> --config runtime.local.json
```

Resume is fail-closed. Before any TEST infobase is created/reused, the runtime checks the persisted state/plan schemas, task ID, workspace identity, baseline/checkpoint bytes, source provenance and the non-secret runtime configuration fingerprint. Changing model/tool/path/attempt policy or editing source outside the durable lifecycle blocks resume without seeding a TEST from unapproved bytes.

A disposable TEST root is reusable only after authoritative initial `UpdateDBCfg` and an atomically persisted readiness marker. A crash after `CREATEINFOBASE` or source load but before that marker leaves an owned but incomplete bootstrap; the next run deletes only that proven-owned tree and recreates it instead of treating `1Cv8.1CD` existence as completion.

If the previous process died while a mutation window was open, the source checkpoint is restored and the owned disposable TEST infobase is recreated before work may continue. If a semantic mutating operation itself reports `UNKNOWN`, the same integration-owned policy recreates the TEST environment and records an evidence-backed `MutationResolution`. Execution-time ambiguity restores the task source baseline and returns to `PLANNING` so SHA-bound authoring/corrective edits are regenerated rather than replayed; verification-time ambiguity preserves the already-authored source and recreates only external TEST state before re-verification.

## Cancellation

`CTRL+C` is cooperative through model/tool controls and owned process runners. Before mutation, cancellation persists a normal terminal `cancelled` task state; normal terminal cleanup removes owned workspace snapshot state and the disposable TEST, so a later attempt of that request starts as a **new task**. If interruption happens while a mutating call may be in flight, the runtime does **not** pretend rollback succeeded: it leaves the mutation-window marker and reports a runtime/ambiguous result so a later resume of that non-terminal ambiguous task must reconcile on a fresh disposable TEST environment. Owned MCP/model/process resources are closed on the CLI exit path.

## Durable task artifacts

The task directory retains the machine-readable `state.json`, executable `plan.json` when planning succeeded, runtime identity/checkpoint metadata, mutation-window marker when ambiguity is unresolved, native evidence references/diagnostics under `evidence/`, and `final-report.json`. Attempt records retain changed resources, bounded diff evidence, normalized tool outcomes and acceptance evidence. Failed/blocked runs are not automatically deleted.

The final report contains the task goal/outcome, final diff statistics, attempt/check history, acceptance criteria/evidence references, blockers/manual action, model provenance and pinned tool provenance. Handled runtime failures also expose a bounded sanitized `runtime_reason` plus manual recovery direction without raw provider/native exception text. `verified=true` is possible only for `completed` state with current PASS evidence for every required criterion and no unresolved runtime ambiguity.

The local composition routes stable `OneCTools` capabilities to their audited owners: `1C_mcp` for source discovery/read/dump/load, the repository workspace for bounded source writes, official 1C CLI/Designer for check/update, and pinned `cc-1c-skills` for typed metadata and managed-form authoring. Supported managed-form plans also receive a repository-owned lazy Enterprise `run_test` backend. On the first Enterprise verification it bootstraps the pinned `cc-1c-skills` web-test runtime inside the owned disposable TEST root and requires Windows PowerShell, the configured Python executable, the 1C web-server extension `wsap24.dll`, and network access for the pinned Node/Playwright/Apache artifacts used by the bootstrap script. Bootstrap readiness is recorded by an atomic run-owned marker; missing or invalid readiness causes only the run-owned partial bootstrap artifacts to be removed and rebuilt on resume. Missing prerequisites keep `run_test` unavailable/fail-closed. No external higher-level Enterprise adapter is required for the supported local managed-form scenario, which currently verifies only a form source-attested as the explicit default object form.

## Stable exit codes

| Code | Meaning |
| ---: | --- |
| `0` | verified task success |
| `2` | terminal task failure |
| `3` | blocked / needs-human / unsupported task |
| `4` | safely cancelled task |
| `5` | CLI/runtime configuration or invocation error |
| `6` | runtime failure, invalid durable runtime state, or unresolved/ambiguous mutation |

A final-report persistence or owned-resource cleanup/close failure also returns `6`; terminal cleanup is still attempted when report persistence fails, and an already completed task is not relabeled successful when its runtime boundary could not finish safely.

## Verification

Normal deterministic checks remain independent from model/1C availability:

```powershell
python -m ruff check .
python -m ruff format --check .
python -m mypy .
python -m pytest -m "not integration"
```

The opt-in/self-hosted gate exercises the local semantic composition against a fresh repository fixture infobase:

```powershell
python -m pytest -m "integration and onec"
```
