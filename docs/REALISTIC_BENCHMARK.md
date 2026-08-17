# Realistic post-Alpha benchmark

Issue #34 adds a separate, opt-in benchmark for the autonomous Product Alpha runtime against
a large non-toy 1C configuration. It is intentionally **not** a Product Alpha Golden release
gate and does not change Golden tasks, fixtures, or thresholds.

## Pinned source

The benchmark uses a sanitized source-only Designer export derived from `Stepa86/1C-Gitter`:

- repository: `Stepa86/1C-Gitter`;
- pinned commit: `ed18d14397db05526453acdbfcdc661359c4eb97`;
- pinned upstream `src` Git tree: `d779930a7f302ca7e70580e0b35228c1b8125647`;
- source directory: `src`;
- license: MIT (`LICENSE` in the pinned archive);
- configuration: `Gitter` 1.1.0.8;
- upstream status: archived.

The source is a standalone configuration rather than an adopted-object extension. It contains
common modules, common and managed forms, catalogs, information registers, reports, roles,
scheduled jobs, data processors and other legacy metadata. The benchmark never uses an
upstream `.1CD`, production credentials, repository storage, or business data.

The upstream source is deliberately **not vendored** into this repository. The fetcher downloads
the exact commit archive and validates the manifest-declared DynamicWrapper executable blobs
directly from ZIP member bytes before extracting the source.

The archived `ирПлатформа` data processor embeds legacy DynamicWrapper X32/X64 executable
payloads as `BinaryData` templates. Windows endpoint protection can reject the X64 payload after
it is written to disk. The benchmark therefore preserves both template XML descriptors and their
normal metadata directories, but replaces only the two `Template.bin` executable payloads with
one deterministic inert byte string. The fetcher does **not** disable or bypass endpoint
protection. Before replacement it hashes the original ZIP bytes and requires the exact pinned Git
blob IDs for both upstream binaries.

The manifest also pins the Git blob ID of the inert replacement. Provenance attestation verifies
the materialized replacement bytes, then substitutes the original upstream blob IDs only while
reconstructing the Git tree hash.

Current Designer also reports an archived-source compatibility error in
`DataProcessors/ирПортативныйСервер/Ext/ObjectModule.bsl`: its exported `ВыполнитьКоманду`
declaration conflicts during server-module validation. None of the curated scored tasks targets
that data processor. Before preflight, the fetcher therefore applies one exact, manifest-pinned
rename of that declaration to `ВыполнитьКомандуСанитизированную`. The original module blob is
verified before the transform; later provenance reverses that one declaration in memory and
requires the reconstructed bytes to hash to the exact upstream Git blob. Missing, repeated, or
otherwise modified seeds fail closed. This is fixed benchmark-environment sanitization, not a
manual repair during a scored task.

After all declared sanitization is virtually reversed, the reconstructed tree must still equal the
pinned upstream `src` tree. This binds the sanitized checkout to the exact upstream snapshot while
retaining the metadata shape that Designer requires and never materializing the blocked executable
bytes. The same attestation runs before and after scored work and rejects source drift, replacement
drift, links/reparse points, extensions, missing MIT provenance, or ambiguous defect seeds before
model/1C execution.

## Task construction and oracle

Each task starts from a fresh copy of the attested sanitized source. Before Product Alpha starts,
the harness injects exactly one deterministic defect that must match exactly once. Product
Alpha sees only the maintenance request and defective configuration.

| Task | Family | Realistic pressure |
| --- | --- | --- |
| `git-email-config-key` | localized bug | local Git helper behavior |
| `git-repository-detection` | business rule | validation/control-flow repair |
| `repository-user-owner-filter` | shared common module | query parameter semantics |
| `adaptation-form-sort` | form | existing managed-form module |
| `managed-form-in-ordinary-app` | metadata | root configuration property |
| `information-register-label` | ambiguous target | similarly named general-purpose modules |

A passing task must restore the **entire materialized sanitized source tree** exactly to its
attested pristine snapshot, complete through the normal autonomous Product Alpha runtime, and
pass an independent Designer configuration check. Unexpected files, unrelated edits, missing
files, manual source repair, or manual TEST repair fail the task.

Before scoring, the harness also performs a source preflight: the pristine sanitized source must
load into a fresh disposable TEST infobase and pass Designer. This prevents source/setup
limitations from being misreported as Product Alpha failures.

## Metrics and performance cliffs

The realistic report embeds the existing `TaskBenchmarkRecord` measurement schema and adds:

- discovery candidate, snippet, context-byte and estimated-token counts;
- selected resource count and discovery truncation;
- exact changed-resource surface;
- separate harness gates and focused follow-up candidates.

Predeclared diagnostic cliffs are any full-configuration dump/load round trip, at least 100
discovery candidates, at least 512 KiB discovery context, Designer verification at least 120
seconds, or Enterprise/web verification at least 120 seconds. These are diagnostics, not
Golden release thresholds.

Failures are categorized as `product-bug`, `unsupported-breadth`, `upstream-tool`, or
`benchmark-environment`. Failed task source and evidence remain in the output directory;
disposable TEST/state are still cleaned. Fixes belong in focused follow-up Issues/PRs rather
than weakening the realistic task or deterministic Golden baseline.

## Static validation

Static manifest validation is safe on every platform:

```powershell
python scripts/validate-realistic-benchmark.py
```

Fetch the exact attested and sanitized source before local source validation or live execution:

```powershell
python scripts/ci/fetch-realistic-source.py `
  --destination C:\bench\1C-Gitter-sanitized `
  --expected-repository Stepa86/1C-Gitter `
  --expected-revision ed18d14397db05526453acdbfcdc661359c4eb97

python scripts/validate-realistic-benchmark.py `
  --source-checkout C:\bench\1C-Gitter-sanitized
```

## Live execution

The live runner requires explicit paid authorization, an exact clean Product Alpha checkout,
the fetched sanitized source checkout, local runtime config, and real 1C:

```powershell
python scripts/run-realistic-benchmark.py `
  --config C:\bench\runtime.json `
  --source-checkout C:\bench\1C-Gitter-sanitized `
  --output C:\bench\realistic-output `
  --product-commit <40-char-product-sha> `
  --max-model-turns 30 `
  --max-paid-input-tokens 1500000 `
  --max-paid-output-tokens 300000 `
  --input-token-allowance-per-call 75000 `
  --output-token-allowance-per-call 16000 `
  --confirm-paid-live-run
```

The dedicated protected workflow is added separately from ordinary PR CI. It must follow the
same trusted default-branch broker pattern as paid Golden: real provider secrets stay in the
trusted broker process, while candidate code receives only the loopback broker token/URL.
