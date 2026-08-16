# Realistic post-Alpha benchmark

Issue #34 adds a separate, opt-in benchmark for the autonomous Product Alpha runtime against
a large non-toy 1C configuration. It is intentionally **not** a Product Alpha Golden release
gate and does not change Golden tasks, fixtures, or thresholds.

## Pinned source

The benchmark uses the source-only Designer export from `Stepa86/1C-Gitter`:

- repository: `Stepa86/1C-Gitter`;
- pinned commit: `ed18d14397db05526453acdbfcdc661359c4eb97`;
- pinned `src` Git tree: `d779930a7f302ca7e70580e0b35228c1b8125647`;
- source directory: `src`;
- license: MIT (`LICENSE` in the pinned checkout);
- configuration: `Gitter` 1.1.0.8;
- upstream status: archived.

The source is a standalone configuration rather than an adopted-object extension. It contains
common modules, common and managed forms, catalogs, information registers, reports, roles,
scheduled jobs, data processors and other legacy metadata. The benchmark never uses an
upstream `.1CD`, production credentials, repository storage, or business data.

The upstream source is deliberately **not vendored** into this repository. A live run must
provide a clean checkout at the exact commit and subtree above. The harness re-attests both
Git identities before/after scored work and rejects source drift, links/reparse points,
extensions, missing MIT provenance, or ambiguous defect seeds before model/1C execution.

## Task construction and oracle

Each task starts from a fresh copy of the pinned upstream source. Before Product Alpha starts,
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

A passing task must restore the **entire** source tree exactly to the pinned upstream snapshot,
complete through the normal autonomous Product Alpha runtime, and pass an independent Designer
configuration check. Unexpected files, unrelated edits, missing files, manual source repair,
or manual TEST repair fail the task.

Before scoring, the harness also performs a source preflight: the pristine pinned source must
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

With a local checkout of the pinned source:

```powershell
python scripts/validate-realistic-benchmark.py --source-checkout C:\bench\1C-Gitter
```

## Live execution

The live runner requires explicit paid authorization, an exact clean Product Alpha checkout,
the pinned source checkout, local runtime config, and real 1C:

```powershell
python scripts/run-realistic-benchmark.py `
  --config C:\bench\runtime.json `
  --source-checkout C:\bench\1C-Gitter `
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
