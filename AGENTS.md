# AGENTS

## Mission
Build the smallest reliable autonomous 1C development loop before adding product polish.

## Know which agent you are
You are a **coding agent developing this repository**. You are not the future runtime 1C developer agent.

The product under development will eventually receive end-user 1C tasks and execute them autonomously. Repository fixture infobases exist only to integration-test that product.

## Read before coding
Before claiming or implementing an Issue, read:

1. this file;
2. `README.md`;
3. `docs/ARCHITECTURE.md`;
4. `docs/DEVELOPMENT.md`;
5. the full Issue body and its `Depends on` entries;
6. open PRs that touch the same architectural area.

Do not implement an Issue whose hard dependencies are not merged unless the Issue explicitly allows parallel scaffolding.

## Architecture boundaries
- `agent/`: planning, orchestration, state, verification, retry policy.
- `tools/`: stable internal capability interface exposed to the product agent.
- `integrations/`: adapters for third-party/open-source/1C tooling.
- `fixtures/onec/`: deterministic 1C integration fixture sources.
- `scripts/ci/`: Windows/1C test lifecycle and CI helpers.
- `tests/`: deterministic unit and integration tests.

The product agent must call stable internal capabilities such as `dump_objects`, `load_changes`, `check_configuration`, and `run_test`. Do not embed direct `1C_mcp`, `cc-1c-skills`, executable paths, or transport details into orchestration logic.

## 1C integration rules
- Real 1C integration runs only against disposable TEST infobases.
- Do not require a human to manually prepare or preserve a TEST database.
- The repository fixture is the source of truth; CI creates a fresh run-specific infobase and removes it after use.
- Current bootstrap platform: 1C:Enterprise `8.3.27.1644`.
- Current Windows bootstrap path: `C:\Program Files\1cv8\8.3.27.1644\bin`.
- Do not duplicate that path in product code. Use configuration/platform discovery. CI may use it as a default.
- Prefer official 1C CLI/Designer capabilities and existing open-source tooling over UI automation or reimplementing platform behavior.
- Prefer partial object/module dumps and loads over full configuration round-trips when supported.
- A successful load is not task completion. Completion requires explicit verification evidence.

## Testing
For Python changes run as applicable:

```text
ruff check .
mypy .
pytest -m "not integration"
```

Add or update tests for every behavioral change.

Unit tests must not require a real 1C installation. Put real-platform tests behind `integration`/`onec` pytest markers and the Windows self-hosted workflow.

When an Issue claims a real 1C capability, mocked tests alone are insufficient: add or update a real integration path unless the dependency is explicitly blocked and documented.

## Failure and retry behavior
- Preserve actionable diagnostics instead of swallowing tool errors.
- A failed verification must feed its diagnostics and relevant diff into the next attempt.
- Fix the smallest plausible cause, then retest.
- Detect repeated identical failures and stop rather than looping forever.
- Always retain a recoverable baseline/diff before destructive changes.

## Parallel-agent rules
- Use one feature branch per Issue/PR.
- Multiple PRs may be active in parallel when their dependencies and touched areas do not conflict.
- Do not claim an Issue already being actively implemented by another agent.
- If your Issue becomes blocked on another PR/CI result, you may work on another independent ready Issue rather than inventing missing APIs.
- Before finalizing, refresh current `main`/open PR context and resolve real integration conflicts.

## Scope discipline
Do not add GUI, installer, SaaS, billing, production-base automation, advanced privacy/DLP, or customer deployment unless the current Issue explicitly requires it.

Do not broaden an Issue merely because adjacent work looks useful. Create or propose a follow-up instead.

## PR definition of done
A PR should include:

- the Issue it closes/advances;
- concise design summary;
- changed architecture/API surface;
- tests added/updated;
- exact checks run and results;
- real 1C integration evidence when required;
- explicit blockers/follow-ups.

Never state that a task is complete solely because code was written or loaded successfully.
