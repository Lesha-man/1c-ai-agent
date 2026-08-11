# 1C AI Agent

Autonomous AI development agent for 1C:Enterprise.

## MVP goal

Turn a natural-language 1C development task into a verified change in a TEST infobase:

1. inspect the relevant configuration objects and BSL;
2. plan the smallest safe change;
3. edit BSL/XML using existing 1C tooling;
4. load only the required changes;
5. run Designer checks;
6. run a 1C:Enterprise acceptance scenario;
7. analyze failures, fix, and retry;
8. return a final diff and verification report.

## Strategy

The project does **not** reimplement the 1C toolchain from scratch. The MVP will integrate existing open-source tooling such as `cc-1c-skills` and `1C_mcp` behind a small internal tools API. The original product code lives primarily in the orchestration, task state, verification, retry loop, and later the commercial UX/runtime.

## Initial architecture

```text
User task
   |
   v
Agent Core
(planner / orchestrator / verifier / retry / state)
   |
   v
Unified 1C Tools API
   |
   +--> cc-1c-skills
   +--> 1C_mcp
   +--> Git
   |
   v
1C Designer / 1C:Enterprise TEST base
```

## MVP non-goals

For the first milestone we intentionally defer:

- SaaS backend and billing;
- GUI and installer;
- production-base automation;
- enterprise/on-prem deployment;
- advanced privacy/DLP policies;
- multi-user collaboration;
- broad support for every 1C configuration and platform version.

The first milestone is successful when the agent can autonomously complete several real tasks against a TEST base, including at least one failure -> fix -> retest cycle.
