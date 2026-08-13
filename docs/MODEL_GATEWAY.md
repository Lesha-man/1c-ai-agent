# Provider-neutral model gateway

Issue #18 defines the model/reasoning boundary used by the product agent. The public contract lives in `tools.model`; provider implementations remain under `integrations/llm/**`. The core therefore never imports OpenAI, Anthropic, Gemini, MCP, or another provider SDK/response type.

## Contract

`ModelRequest` and `ModelTurnResult` use `MODEL_GATEWAY_SCHEMA_VERSION = 1`. A request carries bounded typed context segments, a set of repository-owned semantic tool schemas, an optional strict structured-output schema, and explicit context/tool/output budgets. Every valid request has at least one possible output channel: one semantic tool or a structured-output schema. A result carries validated structured JSON and/or validated tool-call intents, normalized usage/cost, latency, finish reason, provider request provenance, or a typed failure.

Context is deliberately segmented as system/product policy, selected skill context, task-state summary, tool-evidence summary, and user goal. The gateway never requires or persists hidden chain-of-thought. Adapters should return only structured decisions/explanations needed by task state and diagnostics.

## Tool boundary

`semantic_tool_schemas()` derives model-visible tools only from available `tools.onec.CapabilityManifest` entries. Tool names are `CapabilityName` values, not free-form native MCP/provider names. The model does not receive runtime timeout/cancellation controls or a generic `call_tool(name, json)` escape hatch.

Every model-produced call is validated before it becomes a `ToolCallIntent`:

- the semantic capability must have been declared in the current request;
- JSON must be strict (no duplicate object keys, NaN/Infinity, unexpected fields, or excessive nesting/size);
- strings/arrays are bounded by the schema;
- repository domain types such as `SourcePath`, `ConfigurationTarget`, and `TestScenarioId` revalidate semantic arguments;
- invalid or unknown calls turn the whole model turn into `malformed-output`, so a valid partial answer cannot authorize execution beside a malformed call.

`ToolSchema`, `ToolCallIntent`, and successful `ModelTurnResult` values are factory/normalizer-owned. Direct construction cannot bypass request-aware schema or semantic validation. The gateway validates intent only; later planner/executor policy still decides whether a mutating semantic capability is authorized for a task/phase.

## Context and output bounds

`ContextBudget` bounds segment count, per-segment and total input characters, semantic tool count/schema size, structured-output schema/output size, tool-call count, and tool-argument size. Segment provenance is counted in the same input budget whenever it is present. Schema traversal also consumes an aggregate expansion budget while the schema is materialized, so a branching/shared schema cannot allocate an exponentially large provider schema merely to be rejected by the final character check. Exceeding a request/context budget raises `ModelContractError` with `context-limit`; critical context is never silently truncated.

Structured output uses the same strict JSON-schema subset as tool arguments. Integer tokens remain exact Python integers and fractional JSON tokens are parsed as exact decimal values before bounds checks/canonicalization, avoiding binary-float rounding or underflow changes to provider output. Provider adapters may translate the stable schema subset to provider-specific syntax, but must validate again through `tools.model` before exposing a successful result.

## Failures and async lifecycle

Normalized model failures distinguish configuration, authentication, rate limit, timeout, unavailable model, malformed output, context limit, refusal/blocked response, cancellation, and unknown provider failure. Retryability is normalized with the failure class; model transport failures never imply anything about 1C mutation state because model providers do not execute 1C capabilities themselves.

`ModelControls` supports timeout and/or timezone-aware deadline. `ModelGateway.invoke()` is async and ordinary `asyncio` task cancellation propagates rather than being hidden. CPU-bound normalization may run in an owned worker, but an adapter must drain that worker before returning a timeout or propagating cancellation; no invocation worker may survive the completed call.

Optional `ModelUsage` records input/output/total tokens and cost. When all token counts are present, the total must equal input plus output so adapters cannot persist contradictory usage accounting.

## Deterministic scripted model

`integrations.llm.ScriptedModel` provides offline deterministic turns for planner/orchestrator tests. Each `ScriptedStep` can assert the exact `ModelRequest`, return one raw provider-neutral response or normalized failure, and optionally delay to exercise deadline/cancellation behavior. Its normalization worker is invocation-owned and drained on timeout/cancellation.

No real provider/API key and no real 1C gate are required for Issue #18 unit tests.
