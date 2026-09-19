# Product Alpha and SaaS roadmap

This document is a navigation aid. GitHub Issue bodies are authoritative for scope, dependencies,
allowed/forbidden paths, acceptance criteria and validation.

The Product Alpha technical release gate (#33) and realistic-configuration gate (#34) are complete.
The historical graph below explains the foundation; current commercial work follows the SaaS graph
at the end of this document.

## Milestones

### Bootstrap foundation

```text
#1  deterministic 1C fixture + real dump/edit/load/check
```

Only #1 is ready before the real fixture round-trip is merged.

### Foundation wave

After #1 merges, these are intentionally parallel:

```text
#14  stable OneCTools contract
#15  workspace snapshots/diff/rollback
#16  durable task/attempt/acceptance state
#17  pinned lazy cc-1c-skills catalog
#18  provider-neutral model gateway + scripted fake model
```

They own different architectural boundaries and should not invent APIs from one another's unmerged PRs.

### Integration wave

```text
#14 ──┬──> #19  managed 1C_mcp adapter
      └──> #20  official 1C CLI/Designer adapter

#14 + #17 ──> #21  Enterprise acceptance-test adapter
#18 ─────────> #22  first OpenAI provider adapter
```

#19, #20, #21 and #22 can progress in parallel once their declared dependencies are merged.

### Autonomous code loop

```text
#14 + #17 + #19 + #20 ──> #23  targeted discovery/context
#16 + #18 + #23 ────────> #24  planner + acceptance criteria
#15 + #19 + #20 + #24 ─> #25  one-attempt code-only executor
#20 + #25 ──────────────> #26  mutation classification + UpdateDBCfg policy
#16 + #18 + #21 + #25 + #26 ──> #27  verifier + failure/fix/retest
#16 + #22 + #27 ───────────────> #28  local CLI/resume/report
```

#22 is not a construction blocker for #27 because #27 must first be proven with the deterministic scripted model from #18. It becomes required for the real local Product Alpha runtime in #28.

### Product Alpha breadth and quality

```text
#17 + #19 + #20 + #26 + #27 ──────────> #29  metadata changes
#17 + #19 + #21 + #26 + #27 + #29 ───> #30  managed forms

#1 + #21 ──> #31  Golden 1C Development Pack
#27 ───────> #32  fault-injection/no-blind-retry suite

#28 + #29 + #30 + #31 + #32 ──> #33  Product Alpha benchmark / release gate
#33 ────────────────────────────> #34  realistic configuration benchmark
```

## Ready-work waves for multiple coding agents

The coding agents should always derive readiness from current Issue bodies and merged `main`, not from this static list. The expected waves are:

1. **Now:** one agent on #1.
2. **After #1:** up to five independent agents on #14, #15, #16, #17, #18.
3. **As contracts merge:** agents can take #19, #20, #21 and #22 independently.
4. **Core loop:** #23 -> #24 -> #25 -> #26 -> #27 is mostly sequential because those Issues own the same orchestration path.
5. **After #27:** #28, #29 and #32 can progress in parallel when their own dependencies are ready; #31 can already be prepared after #21.
6. **Then:** #30, followed by #33.
7. **Post-Alpha:** #34.

A queued self-hosted CI job does not make an Issue blocked. Agents may continue useful review/diagnostic work or take a second genuinely independent ready Issue according to `docs/AGENT_OPERATIONS.md`.

## Product Alpha exit

Product Alpha is not declared by code completion alone. #33 is the technical release gate.

The benchmark must use:

- the actual local runtime from #28;
- the real configured model adapter;
- pinned skill/tool revisions;
- disposable fresh 1C infobases;
- independent acceptance verification;
- no manual source or TEST-base repair during a scored task;
- at least one demonstrated failure -> corrective change -> retest -> PASS path.

## Post-Alpha SaaS commercialization

The technical-core gate is complete. SaaS is now the target commercial composition, with privileged
1C execution remaining on the customer's machine.

```text
                         #218 SaaS/worker architecture
                          /          |          \
                         v           v           v
                    #205 Worker   #219 Cloud   #220 Security
                         |           |           |
                         |           +-----+-----+
                         |                 |
                         +---------------> #221 SaaS UI
                         |
                         +---- #220 -----> #222 Worker distribution

                    #219 + #220 ---------> #223 Billing
                    #219 + #220 ---------> #225 Operations

              #205 + #219 + #220 + #221 -> #224 SaaS Alpha gate
```

Execution order:

1. **#218 first** freezes authority, data handling and the versioned transport-independent remote
   semantic capability protocol.
2. **#205, #219 and #220** may then proceed in parallel against that contract.
3. **#221** consumes the cloud API/security model and worker/base identities; the browser never
   connects directly to the worker.
4. **#222** packages the already-functional worker and is required before external customer beta.
5. **#225** adds hosted deployment/migrations/observability/recovery and is also required before
   external customer beta.
6. **#223** adds metering/plans/subscriptions and is required before paid beta.
7. **#224** proves the first real browser -> cloud agent -> customer worker -> 1C end-to-end flow.

The local Product Alpha runtime remains a developer/integration harness over the same agent/task/tool
contracts. It is not the commercial UI and must not become a second autonomous architecture.
