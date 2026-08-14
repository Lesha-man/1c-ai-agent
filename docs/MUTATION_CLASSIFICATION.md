# Mutation classification and database-update policy

Issue #26 introduces a deterministic boundary between the actual workspace diff and the explicit `UpdateDBCfg` capability.

## Invariant

`UpdateDBCfg` is never selected from the natural-language task alone. The current attempt is reclassified from its actual `WorkspaceDiff` every time the policy is evaluated. Planner intent is retained only as secondary diagnostic context.

The versioned classification schema is `1`; the initial policy is `onec-8.3.27.1644-v1`.

| Actual class | `UpdateDBCfg` policy |
| --- | --- |
| code-only BSL | no |
| metadata-structural | yes |
| form/interface-only XML | no |
| mixed | unknown / fail closed |
| no-op | no operation, but execution anomaly / fail closed |
| unknown or unsupported | unknown / fail closed |

The initial structural set is deliberately narrow and conservative: `Configuration.xml` and XML under metadata roots that can own database structure (catalogs, documents, constants, registers, enums, plans, business processes/tasks and related type definitions). Managed-form XML is recognized before the structural-root rule. Unrecognized XML remains unknown instead of guessing.

## Execution

`agent.mutation.enforce_database_update_policy`:

1. classifies the supplied actual diff again;
2. records the exact path/rule facts as bounded, reconstructable durable implementation evidence;
3. blocks no-op, mixed and unknown changes before any update call;
4. skips code-only/form-only changes;
5. for structural changes, requires the semantic `update_database` capability and invokes it exactly once;
6. records the normalized tool outcome/evidence before returning;
7. treats an unknown mutation state as reconciliation-required and never reports success without native-result evidence.

The classifier processes at most 32 paths semantically in one attempt. A wider change is classified `unknown` and fails closed. For overflow classifications, `changed_paths` intentionally contains only the first 32 path identities; durable facts retain the total path count, the truncation rule, and any planner-versus-actual context. The field is therefore a bounded diagnostic prefix in the overflow case, not a complete path inventory.

The first code-only executor remains intentionally narrower than the generic policy seam. Immediately before Designer verification it classifies the current workspace diff, persists classification evidence and proceeds only for `code-only/no-update`. Any drift outside that class is a safety blocker; it never broadens itself into metadata execution owned by later Issues.

## Real 1C evidence

The real integration path starts from a fresh disposable fixture, establishes a baseline database configuration, changes only a temporary copy of `Configuration.xml`, computes the actual workspace diff, loads that changed configuration, routes the diff through the policy, performs one official `UpdateDBCfg`, then runs the Designer configuration check. The existing real executor integration simultaneously proves that a code-only BSL attempt skips database update.

No production/customer infobase policy is introduced here.
