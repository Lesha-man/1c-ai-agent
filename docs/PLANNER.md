# Planner boundary

The planner turns bounded discovery evidence into a repository-owned executable `Plan`. It does not execute mutations and it does not expose provider-native tool names to the model.

## Inputs

The planner receives:

- durable `TaskState` and user goal;
- a bounded `DiscoveryBundle` with source/metadata provenance;
- the repository-owned `OneCTools` capability manifest;
- the repository-owned `MetadataCapabilityManifest` when typed metadata authoring is available;
- bounded read-only follow-up evidence from `search_code` / `read_text`.

Planning remains read-only. Model tool calls are restricted to semantic search/read operations; native MCP/provider SDK calls are never part of a plan.

## General plan invariants

Every executable plan has a bounded resource set, implementation steps, exact required capabilities, required acceptance criteria and matching verification steps. Mutating resources must be backed by durable discovery evidence or an explicit read-only discovery step. Broad/full-configuration changes require an explicit evidence-backed justification.

`change_class` is derived from the actual mutating resource classes. Code-only plans use `source-edit`; metadata/form plans cannot pretend to be source-only. Behavioral code changes require Enterprise acceptance unless the user intent is explicitly static/source-only.

## Typed metadata plans

Product Alpha metadata planning is deliberately narrow. A metadata plan is executable only when all of the following are true:

- `change_class=metadata` and `expected_mutation=configuration-change`;
- there is exactly one repository-owned typed `metadata_requests` entry;
- the request is an `add_attribute` operation supported by the current `MetadataCapabilityManifest`;
- the typed request targets exactly one existing mutating `configuration-target`;
- that target is fully resolved by durable discovery evidence before execution; a deferred discovery step cannot authorize mutation;
- the implementation sequence contains one dump-backed authoring step for that target and a later explicit partial `load_changes` step for the same target;
- `required_capabilities` exactly matches the semantic capabilities used by implementation and verification;
- required Designer and database acceptance criteria are present for the structural change.

The model expresses semantic intent such as “add attribute `NewField` as `String(50)`”. It does not produce generic 1C XML. The typed request is bound to the plan so execution cannot substitute another object, attribute, or type.

Detailed upstream editor identity is integration-owned. Planner context receives only the repository-owned opaque metadata tool attestation and supported semantic scope; it must not depend on `cc-1c-skills`, MCP server names, provider SDKs, absolute 1C paths, or native tool vocabulary.

## Unsupported breadth

A capability being present is not the same as an executor existing for a compound task. Unsupported mixed code+metadata and managed-form paths remain `not-supported-yet` until an actual repository-owned execution composition and real fixture evidence exist. The planner must return unsupported/blocked rather than inventing an API or falling back to free-form XML.

## Verification contract

Acceptance criteria describe observable outcomes, not tool return codes. Designer, database and Enterprise verification steps use only their repository-owned semantic capabilities. Planning never treats `load_changes`, `UpdateDBCfg`, an editor exit code, or any other mutating tool success as completion.

Metadata existence/type is additionally attested by the metadata execution path after the database update; normal acceptance verification still owns the required task criteria.

## Ambiguity and bounded context

If discovery is ambiguous, truncated in a way that removes required evidence, or missing an authoritative target, the planner must request bounded read-only follow-up evidence or return `needs-human`/blocked. Omitted evidence cannot authorize a plan. Follow-up evidence must actually resolve the competing resources it claims to resolve.

## Failure handling

Schema errors, unsupported capabilities, unsafe scope, native-tool leakage, missing metadata request binding, unresolved metadata targets, and missing structural load authorization are rejected before execution. Execution/retry semantics are owned by the executor and repair orchestrator; the planner does not replay mutations.
