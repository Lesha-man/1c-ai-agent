# 1C change modes

The local Product Alpha runtime separates **where a task discovers the vendor/base
configuration** from **where it is allowed to mutate source**. The base configuration remains the
discovery source. In extension modes, a configured extension template is copied once into a
task-owned extension source before the durable baseline is created, so base and extension files
never share a mutable workspace.

## Modes and config schema

`change_mode` is a local-runtime policy, not a model hint.

- `extension-first` — use the extension only when repository-owned eligibility accepts the
  validated plan. If the plan is not extension-safe, the runtime blocks unless
  `allow_direct_fallback` is explicitly `true`.
- `extension-only` — never select base-configuration mutation. Unsupported plans are blocked with
  the recorded policy reason. `allow_direct_fallback` cannot override this mode.
- `direct` — preserve the historical single base-workspace mutation path; extension state/template
  is not materialized for the task.

Config schema versioning preserves existing durable behavior:

- schema `1` is the legacy runtime contract. If `change_mode` is absent it means `direct`, and its
  runtime identity payload remains compatible with tasks created before change modes existed;
- schema `2` is the current contract. A newly created schema-2 config defaults to
  `extension-first` when `change_mode` is omitted;
- explicitly introducing extension policy through runtime overrides upgrades a legacy config to
  schema `2` rather than silently reinterpreting schema `1`;
- schema `4` adds the immutable effective-configuration manifest with pre-existing extensions;
- schema `5` adds a trusted `existing_extension_mutation_target` bound by extension name and
  exact source fingerprint. That selection is runtime/operator input, never model output.

The repository-certified extension-safe subset remains deliberately bounded. Code-only/source-
edit plans may target the legacy managed application module, a managed-client common module, or a
managed FormModule only when repository-owned inspection proves the exact logical base source, the
task-owned physical extension source, source fingerprints, and the required adopted identity. For
FormModule this includes the ordinary base parent/form identities, adopted task-extension parent
and form UUID mappings, registered form identity, an existing managed `BaseForm` representation,
and an already existing task-owned `Module.bsl`; the model does not invent adoption XML or UUIDs.
A pre-existing extension that owns the same effective module or form representation blocks
automatic precedence and cannot authorize direct fallback. In addition to the certified code-only
module classes, task-owned extensions now support a bounded managed-form structural subset for
Catalog/Document forms over already-existing metadata: (1) add one root InputField bound to an
existing object attribute and (2) add one new UsualGroup containing one bound InputField. The
repository resolves/adopts the exact base form through pinned tooling, stores the authoritative
base/form identity, rejects competing pre-existing form layers, and verifies the generated form
tree semantically. Extension-form authoring reads existing-attribute binding and explicit
DefaultObjectForm authority from the immutable logical-base metadata rather than assuming the
adopted parent repeats those base properties. The model never authors raw Form.xml, adoption UUIDs,
parent links, selectors,
or arbitrary layout trees. Server-only common modules, catalog/document object or manager modules,
arbitrary BSL paths, broader metadata/form/mixed/new-object changes, arbitrary existing-control
property rewrites, complex nesting, and base-dump mutation plans remain unsupported by this default
policy. Planner/model confidence cannot expand this set. Missing certified extension paths may be
treated as unsupported; filesystem, containment, link/reparse, corruption and other I/O errors fail
closed and cannot authorize direct fallback.

Example new local config:

```json
{
  "schema_version": 2,
  "change_mode": "extension-first",
  "allow_direct_fallback": false,
  "extension_source_root": "C:/work/my-extension-template",
  "extension_name": "MyProjectPatch"
}
```

`extension_source_root` is creation input, not durable task state. It must be a real directory
separate from the mutable base workspace and task-owned destination when a new extension task is
created. The runtime copies it into the task-owned extension scope; a task never writes the
template itself. Resume reopens that task-owned copy and therefore does not require the original
template to remain present. If no template is configured, an extension-first task is not silently
converted to a direct edit.

### Selecting one existing extension

Schema 5 can select one extension already present in the immutable effective manifest:

```json
{
  "schema_version": 5,
  "change_mode": "extension-only",
  "allow_direct_fallback": false,
  "existing_extension_mutation_target": {
    "extension_name": "OurCustomizations",
    "expected_source_fingerprint": "<sha256>"
  }
}
```

The selected name is resolved only against the trusted pre-existing-extension manifest. Unknown
names, fingerprint mismatch, direct/base fallback, or a simultaneous separate
`extension_source_root` fail before mutation. For selected-infobase product intake the caller may
supply the trusted extension name after capture; the runtime binds it to the fingerprint captured
from that exact effective manifest and forces `extension-only`.

Selection grants permission only to a **task-owned clone**. The authoritative selected-extension
source remains immutable. The clone must initially have the same tree fingerprint, then all
authoring/repair uses the existing isolated extension workspace and the original extension name for
Designer `-Extension` operations. The immutable selected layer stays in the fresh TEST baseline;
the current clone is then loaded over that same extension identity. Other pre-existing extensions
remain read-only conflict evidence and are never filtered unless their immutable snapshot identity
exactly matches the trusted selected layer.

The selected-existing implementation intentionally permits only repository-certified #94
code-only BSL mutations. Structural metadata/form plans remain blocked for a customer-owned
selected-existing target: the #96 managed-form structural capability applies only to a separate
task-owned extension and never silently edits the selected customer extension.

Apply-back remains #98's explicit verified-candidate/approval action. Its normal same-name collision
guard remains fail-closed for generic task extensions; replacement of a captured existing extension
is permitted only when delivery receives the same trusted selected-extension name and original
source fingerprint and both match the captured destination layer.

## Durable target, resume and rollback

After the validated plan exists, repository policy records `change-target.json` beside durable task
state. Legacy schema 1 preserves the original target-only contract. Schema 2 additionally records
the ordered typed extension bindings: logical base source, physical task-extension source, module
class, binding-time module hashes, metadata/representation hashes, canonical base/extension UUIDs,
and an immutable binding identity. Once selected, neither the mutation scope nor that
module/adoption mapping can change in the same durable task. Accepted replans may update plan
id/revision/reason while retaining the same target and binding identity; mutable authored extension
BSL bytes are deliberately excluded from the immutable identity.

The composite workspace checkpoint stores a canonical fingerprint of the **immutable safety
identity** (schema/task/mode/effective target and schema-2 binding identities), while
`change-target.json` stores current accepted plan provenance and binding-time evidence. This
permits provenance and authored extension bytes to advance without switching mutation scope or
adoption mapping. Normal resume requires sidecar provenance to match the latest persisted plan and
the checkpoint fingerprint to match the immutable target. Existing schema-1 managed-application
tasks remain resumable and cannot silently widen to another module class. Selected-existing tasks
use change-target schema 4, which adds the trusted extension name/fingerprint to the immutable
policy fingerprint. Replan, repair and resume must present that same identity; switching extension
or changing the authoritative selected source fails closed.

There is one deliberately narrow crash-recovery window: if `change-target.json` was durably written
but the matching policy checkpoint was not yet saved, resume may continue only while task state is
still pre-mutation (`EXECUTING` with no current attempt). Authoring then re-evaluates the persisted
plan, selects the same immutable target and saves the policy checkpoint before any mutation window
opens. Once an attempt/mutation has started, missing or mismatched checkpoint provenance fails
closed.

Legacy schema-1/direct tasks keep the historical single workspace identity and resume through the
legacy runtime path; they are not forced through the composite `scoped-v1.*` identity parser.

Base and extension sources have independent snapshot stores. Task/attempt snapshots combine both
stores into one durable checkpoint, and rollback restores **both** scopes. Unknown 1C mutation
state still follows the existing rule: recreate the disposable TEST before retry. If the effective
target is the extension, reconciliation also reloads the task-owned extension into the fresh TEST,
runs extension `CheckConfig`, then extension `UpdateDBCfg` before verification can continue. For
a selected existing target, recovery first revalidates the authoritative selected source
fingerprint; drift blocks recovery before TEST recreation. Source rollback never substitutes for
infobase reconciliation.

The public final report records `change_mode`, `mutation_target`, `change_policy_reason`,
`change_policy_provenance` (schema version plus the current accepted plan id/revision), typed
`extension_bindings`, and `diff_scopes`. For a selected existing extension it additionally
records the original extension identity/fingerprint, clone baseline, verified candidate fingerprint
and the sanitized complete effective-configuration manifest (including immutable extension
fingerprints, never source paths). Binding hashes describe the source/adoption evidence at
target selection; the final diff remains authoritative for authored bytes. Base paths retain
historical relative names for compatibility; extension changes are namespaced as `extension/...`
in the public diff. Scope totals/provenance are computed structurally from the independent
base/extension diffs, not inferred from that string prefix.

## 1C verification

Extension source is loaded through typed Designer operations using `-Extension <name>` only on a
disposable TEST infobase. `LoadConfigFromFiles`, extension-scoped `CheckConfig`, and extension
`UpdateDBCfg` require native result evidence. A timeout/cancellation/non-zero mutation result after
the Designer process starts is treated as unknown mutation state and requires TEST recreation.

The default runtime does not implicitly weaken 1C safe-mode/security settings just to make a module
class pass. Repository-owned eligibility therefore selects only module classes covered by the
current explicit behavioral contract. A future relaxed/trusted attachment mode is allowed only as
a separately selected repository-owned policy with durable provenance and dedicated real-1C
coverage; this PR does not introduce that policy.

The real-1C acceptance paths use fresh disposable TEST infobases and negative controls. The common-
module scenario proves that Enterprise resolves the authored managed-client interception result.
The FormModule scenario prepares the managed base form and adopted task-owned form representation
through pinned reviewed 1C tooling before the task baseline, binds the exact FormModule through
production policy, changes only its BSL, then proves the effective form behavior changes in
Enterprise. The structural managed-form scenario starts from the authoritative base form, adopts it
into a task-owned extension through pinned cfe-borrow, proves the unmodified adopted form fails the
semantic browser assertion, then applies both supported typed structural operations and requires a
fresh browser PASS with editable/readable values. It also verifies the base source tree remains
byte-for-byte unchanged. A successful Designer load/check/update, generated XML, or source dump alone
is never treated as proof of the user-visible behavior.

This does not disable endpoint protection, kill unrelated 1C processes, or turn a successful file
write/load exit code into completion without authoritative verification evidence.

## Benchmark isolation

Existing Product Alpha Golden tasks explicitly run in `direct` mode so a new runtime default cannot
silently change the experiment they measure. Extension-first scalability/behavior belongs to
separate extension-specific validation.

## Vendor-update implications

Extension-first keeps supported task edits out of the vendor/base source, which makes later vendor
updates easier to compare and rebase operationally. It does **not** prove that an extension remains
compatible with a newer vendor release. After a vendor update, validate the extension template
against that exact base revision in a fresh disposable TEST before using it for new tasks.
