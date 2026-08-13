# OpenAI Responses adapter

The OpenAI integration lives under `integrations/llm/openai` and implements the repository-owned
`ModelGateway` contract. Provider SDK objects never cross into `agent/` or `tools/`.

## Runtime configuration

The runtime pins `openai==2.48.0`. Create `OpenAIResponsesSettings` with an explicit model ID and
request policy. The API key is read from `OPENAI_API_KEY` by default; `api_key_env` can point at a
different secret environment variable. The credential value is never included in configuration
provenance.

`store` is always sent explicitly to the Responses API and defaults to `False`. The adapter also
sends `truncation="disabled"`, uses the model-gateway context/schema bounds, and disables SDK-level
automatic retries. `max_transport_retries` controls the adapter's own bounded retries for rate
limits, timeouts, and transport/service unavailability. Authentication, configuration, malformed
output, refusal, and context-limit failures are not retried.

Only repository-owned semantic capabilities from `ToolSchema` are translated to custom function
tools. Built-in web/file/code/MCP tools are never added by this adapter. Provider tool arguments and
structured output are validated again by `tools.model.normalize_response` before they can become a
tool intent or structured result.

`OpenAIResponsesModel.provenance()` exposes only non-secret configuration: provider, pinned SDK
version, model, storage choice, reasoning effort, output-token limit, and retry count.

## Live smoke

Ordinary CI uses mocked provider responses and requires no API key or paid request. An explicit live
smoke exists at `tests/integration/test_openai_responses_live.py` and runs only when all of the
following are set:

```powershell
$env:OPENAI_LIVE_SMOKE = "1"
$env:OPENAI_MODEL = "<configured Responses-capable model>"
$env:OPENAI_API_KEY = "<secret>"
python -m pytest tests/integration/test_openai_responses_live.py -m integration
```

The smoke uses `store=False`, sends no repository source, and asks only for a tiny structured object.

## Adding another model provider

A second provider should implement `tools.model.ModelGateway` in its own `integrations/llm/<provider>`
package, translate only `ModelRequest` context/tool/schema values, normalize all provider outcomes
into `RawModelResponse`/`ModelTurnResult`, and keep provider SDK types/configuration inside that
package. Planner and orchestrator code must continue to depend only on `tools.model`.
