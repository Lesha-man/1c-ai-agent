# Runtime model profiles

Local runtime schema version 3 supports four repository-owned, provider-neutral model stages:

- `planning`
- `authoring`
- `repair`
- `final_review`

The top-level `provider`, `model`, `api_key_env`, and `reasoning_effort` form the explicit fallback profile. An omitted `model_profiles` value (or JSON `null`) means every stage uses that fallback. A missing stage in a `model_profiles` object also inherits the fallback. A present stage object may override any fallback field. If it changes `provider` without also specifying `model` or `api_key_env`, those omitted values use the selected provider's repository-owned defaults; an omitted `reasoning_effort` becomes provider-default (`null`) on a provider change. Unknown stage names and unknown profile fields fail closed.

Schema versions 1 and 2 keep their existing single-profile identity and execution behavior. The runtime deterministically exposes that single profile as the effective profile for all four stages, so existing configs do not need migration just to keep running. Schema version 3 fingerprints the effective non-secret profile of every stage. Changing only `final_review`, for example, changes runtime identity and therefore fails the existing resume-identity preflight for a task created under the previous profile set. Conversely, when all four stages are explicit, changing an unused fallback does not change runtime identity.

Credentials are never stored in model-profile identity. `api_key_env` contains only an environment-variable name; the actual credential remains in process environment. Credential preflight covers the effective stage profiles, so an unused fully overridden fallback does not require an unrelated credential. Stage/provider/reasoning capability validation is local and fail-closed before a paid request. Runtime composition does not automatically fall back to another provider or weaker reasoning effort.

The existing CLI `--provider`, `--model`, `--api-key-env`, and `--reasoning-effort` switches remain single-profile overrides for legacy/fallback-only configurations. When schema version 3 contains explicit `model_profiles`, those global switches fail closed instead of silently changing only an unused fallback; stage-specific settings should be changed in `model_profiles`.

`runtime.local.example.json` is the GPT-first Product Alpha recommendation. OpenAI remains the fallback provider, planning/authoring/repair use `high`, and `final_review` is configured with the strongest currently registered OpenAI reasoning profile (`max`). Reasoning labels are provider capabilities, not universal stage values: alternative providers remain explicitly selectable through the same profile contract and unsupported combinations are rejected by provider capability metadata.

Runtime composition creates the effective planning client first and shares it with any stage that has an identical effective profile. Different effective profiles create separate owned clients lazily when their stage is first invoked. Every created client is closed exactly once by the session-owned model pool. Cancellation during close is deferred until all owned model clients and the remaining base session resources have completed cleanup; stage cancellation never closes a shared client out from under another stage.

Every stage gateway goes through the same provider-neutral paid-budget ledger used by Golden/paid runs. A denied reservation returns before provider dispatch, so a stronger `final_review` profile cannot bypass remaining call/token limits. Aggregate model usage remains available for existing #33/#34/#64 consumers while stage-attributed usage is recorded separately.

For schema-v3 Product Alpha tasks, the existing `final_review` model stage is now a reusable adversarial gate inside the bounded development loop. After source/metadata/form authoring records current cheap diff evidence—and before the first `load_changes`, Designer check, `UpdateDBCfg`, Enterprise, browser, or business acceptance call—the gate reviews the exact cumulative candidate and current plan revision. A P1/P2 finding prevents expensive verification, feeds the normal repair loop, and requires a materially changed candidate plus a fresh review PASS. A durable exact-candidate binding authorizes authoritative verification; source or plan mutation makes it stale. Verification failure returns diagnostics to the same repair/re-review loop. When authoritative evidence passes for the unchanged binding, completion is deterministic and does not spend a second review model turn. Review refusal, timeout, malformed output, stale candidate state, unresolved UNKNOWN mutation, or exhausted review budget fail closed. The reviewer remains a pre-filter and never replaces Designer, database, Enterprise, browser, or other authoritative acceptance evidence.

Final runtime reports add `model_stages` plus aggregate `model_usage`. Each stage reports configured provider/model/reasoning, model turns, input/output/total tokens and cost when the provider supplies them, and measured invocation latency. The `final_review` stage additionally carries bounded durable review telemetry: whether review ran, the final verdict, round and re-review counts, persisted P1/P2 finding summaries, development iterations, findings caught before expensive verification, avoided and actual expensive verification invocations, and verification failures that required repair. Schema-v3 Golden benchmark reports include effective stage configuration in top-level model provenance and copy per-task stage provenance/usage/review telemetry from the normal final report; if final-report creation itself fails, the benchmark records only sanitized configured provenance plus already-observed stage usage. Existing aggregate benchmark fields and thresholds are unchanged, and legacy task records do not gain a `model_stages` field unless stage data actually exists.

## Prompt cache identity and telemetry

The OpenAI Responses adapter sends a deterministic, bounded `prompt_cache_key` derived
from the effective model settings, the leading immutable system-policy/selected-skill
segments, explicitly cache-stable repository capability contracts, declared tools, and
structured-output schema. Ordinary task/tool evidence is dynamic by default and is excluded
from cache identity together with task goals, request IDs, private source contents,
credentials, and raw local paths. The complete request is still sent in its original order;
the key only groups requests that share the same stable semantic prefix, while the provider
remains responsible for exact-prefix cache matching.

Changing the model, credential environment binding, reasoning effort, storage mode, output
limit, stable policy/skill/capability prefix, tool declarations, or output schema invalidates
the identity. Different provider adapters do not share this OpenAI-specific routing key.

Runtime, Golden, and realistic reports retain aggregate input/output/total token semantics
and add optional `cached_input_tokens`, `cache_write_tokens`, `reasoning_output_tokens`, and
`cache_read_ratio` fields per stage and in aggregate. A field is `null` when the provider did
not report it for every contributing turn; reports never turn unknown cache details into zero
or publish a misleading partial ratio. `cache_read_ratio` is cached input divided by total
input only when both complete totals are known and total input is non-zero. Dollar cost
remains `null` unless the provider supplies billing data.

Paid-budget reservations continue to charge conservative full input/output allowances before
dispatch and settle against total provider-reported input/output tokens. Cached-input details
are telemetry only: they never lower a pre-dispatch ceiling or authorize another request.

