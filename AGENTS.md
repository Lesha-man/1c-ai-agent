# AGENTS

## Goal
Build the smallest reliable autonomous 1C development loop before adding product polish.

## Working rules
- Work only against TEST/development infobases unless an issue explicitly changes that policy.
- Prefer existing 1C tooling over reimplementing platform behavior.
- Keep `cc-1c-skills` and `1C_mcp` behind adapters; agent-core code must not depend directly on third-party command names.
- Prefer minimal object/module dumps and minimal loads over full configuration round-trips.
- A successful load is not task completion. Completion requires explicit verification against acceptance criteria.
- On a failed verification, preserve the failure context, fix the smallest plausible cause, and retest.
- Always retain a recoverable diff/rollback point before applying changes.
- Do not add SaaS, billing, GUI, installer, privacy/DLP, or production automation unless the current issue requires it.

## Quality
- Format/lint Python with `ruff`.
- Type-check with `mypy`.
- Test with `pytest`.
- Add tests for agent-state transitions, retry behavior, tool adapters, and failure cases.
- Avoid network and real-1C dependencies in unit tests; isolate them behind adapters and use fakes.

## Architecture boundaries
- `agent/`: planning, orchestration, state, verification, retry policy.
- `tools/`: stable internal capability interface exposed to the agent.
- `integrations/`: adapters for third-party/open-source/1C tooling.
- `tests/`: deterministic unit/integration tests with fakes where possible.

The agent must call internal capabilities such as `dump_object`, `load_changes`, and `run_test`; it must not embed direct `1C_mcp` or `cc-1c-skills` invocations in orchestration logic.
