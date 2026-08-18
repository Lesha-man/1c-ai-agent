# 1C change modes

The local Product Alpha runtime separates **where a task discovers the vendor/base
configuration** from **where it is allowed to mutate source**. The base configuration remains the
discovery source. A configured extension template is copied once into a task-owned extension
source before the durable baseline is created, so base and extension files never share a mutable
workspace.

## Modes

`change_mode` is a local-runtime policy, not a model hint. Its default is `extension-first`.

- `extension-first` — use the extension only when repository-owned eligibility accepts the
  validated plan. If the plan is not extension-safe, the runtime blocks unless
  `allow_direct_fallback` is explicitly `true`.
- `extension-only` — never select base-configuration mutation. Unsupported plans are blocked with
  the recorded policy reason. `allow_direct_fallback` cannot override this mode.
- `direct` — preserve the existing base-configuration mutation path.

The current extension-safe subset is intentionally narrow: code-only/source-edit plans whose
mutating resources are existing `.bsl` files in the task-owned extension source. Metadata, form,
mixed, new-object and base-dump plans are not declared extension-safe. Planner/model confidence
cannot expand this set.

Example local config:

```json
{
  "change_mode": "extension-first",
  "allow_direct_fallback": false,
  "extension_source_root": "C:/work/my-extension-template",
  "extension_name": "MyProjectPatch"
}
```

`extension_source_root` is a **template**. It must be a real directory separate from the mutable
base workspace. The runtime copies it into the task-owned extension scope; a task never writes the
template itself. If no template is configured, an extension-first task is not silently converted
to a direct edit.

## Durable target, resume and rollback

After the validated plan exists, the repository policy records `change-target.json` beside the
durable task state. The record includes the configured mode, effective target, plan identity and
reason. A selected non-null target cannot change later in the same durable task. Resume also
requires the record's plan id/revision to equal the latest persisted task plan revision. A canonical
fingerprint of the whole decision is embedded as synthetic metadata in the normal composite
workspace checkpoint, which is already bound to the persisted task-state hash. Deleting or editing
`change-target.json` without the matching checkpoint therefore fails closed before mutation. Runtime
config identity includes the mode, fallback flag, extension template path and extension name, so
changing policy/configuration makes normal resume preflight fail closed.

Base and extension sources have independent snapshot stores. Task/attempt snapshots combine both
stores into one durable checkpoint, and rollback restores **both** scopes. Unknown 1C mutation
state still follows the existing rule: recreate the disposable TEST before retry; source rollback
never substitutes for infobase reconciliation.

The public final report records `change_mode`, `mutation_target`, `change_policy_reason`,
`change_policy_provenance` (schema version plus the exact plan id/revision that selected the
target), and `diff_scopes`. Base paths retain their historical relative names for direct-mode
compatibility; extension changes are namespaced as `extension/...`.

## 1C verification

Extension source is loaded through typed Designer operations using `-Extension <name>` only on a
disposable TEST infobase. `LoadConfigFromFiles`, extension-scoped `CheckConfig`, and extension
`UpdateDBCfg` require native result evidence. A timeout/cancellation/non-zero mutation result after
the Designer process starts is treated as unknown mutation state and requires TEST recreation.

This does not disable endpoint protection, kill unrelated 1C processes, or turn a successful file
write/load exit code into completion without authoritative Designer verification.

## Vendor-update implications

Extension-first keeps supported task edits out of the vendor/base source, which makes later vendor
updates easier to compare and rebase operationally. It does **not** prove that an extension remains
compatible with a newer vendor release. After a vendor update, validate the extension template
against that exact base revision in a fresh disposable TEST before using it for new tasks.
