# Realistic post-Alpha benchmark

Issue #34 adds a separate, opt-in benchmark for testing the autonomous Product Alpha runtime
against a large non-toy 1C configuration. It is intentionally **not** a Product Alpha release
gate and does not change any Golden thresholds or fixtures.

## Pinned source

The benchmark uses the source-only Designer export from `Stepa86/1C-Gitter`:

- repository: `Stepa86/1C-Gitter`;
- pinned revision: `ed18d14397db05526453acdbfcdc661359c4eb97`;
- source directory: `src`;
- license: MIT (`LICENSE` in the pinned upstream checkout);
- configuration: `Gitter` 1.1.0.8;
- upstream status: archived.

The source is a standalone configuration rather than an adopted-object extension. It contains
common modules, common and managed forms, catalogs, information registers, reports, roles,
scheduled jobs, data processors and other legacy metadata. The benchmark never uses an
upstream `.1CD`, repository storage, production credentials, or business data.

The 85 MB upstream source is deliberately **not vendored** into this repository. A benchmark
run must materialize the exact pinned commit outside the product checkout and pass that
read-only checkout to the runner. Each scored task receives its own copied source tree and a
fresh disposable TEST infobase.

## Task construction

The source starts from the pinned upstream state. Before Product Alpha starts, the harness
injects one deterministic, task-specific defect that is required to match exactly once.
Product Alpha receives only the maintenance request and the defective configuration.

The six curated task families are:

| Task | Family | Realistic pressure |
| --- | --- | --- |
| `git-email-config-key` | localized bug | local Git helper behavior |
| `git-repository-detection` | business rule | validation/control-flow repair |
| `repository-user-owner-filter` | shared common module | query parameter semantics |
| `adaptation-form-sort` | form | existing managed-form module |
| `managed-form-in-ordinary-app` | metadata | root configuration property |
| `accumulation-register-label` | ambiguous target | similarly named general-purpose modules |

The independent oracle is not model-authored. A passing task must restore the pinned source
tree exactly and pass a fresh Designer configuration check. Any unexpected file, unrelated
edit, missing file, manual source repair, or manual TEST repair fails the task.

## Separation from Golden

`tests/realistic` owns the realistic manifest, task seeds, metrics and runner. `fixtures/onec`
remains the deterministic Golden baseline. Realistic failures must never be hidden by changing
Golden thresholds, task oracles, or Product Alpha behavior solely for the benchmark.

The realistic report reuses `TaskBenchmarkRecord` fields so model turns, attempts, operation
counts, wall time, verification time and change surface can be compared with Golden results.
It additionally records discovery candidate count, selected resources, context bytes,
estimated context tokens and truncation.

Predeclared performance-cliff signals include:

- any full-configuration dump/load round trip;
- at least 100 discovery candidates;
- at least 512 KiB of discovery context;
- Designer verification taking at least 120 seconds;
- Enterprise/web verification taking at least 120 seconds.

These are diagnostics, not Product Alpha release thresholds.

## Failure handling

A failed scored task preserves its task directory and evidence. The report categorizes failure
as a product bug, unsupported breadth, upstream/tool limitation, or benchmark-environment
limitation and emits a focused follow-up candidate. Fixes belong in separate Issues/PRs with a
general regression test; the scored source/task is not manually patched to make a run pass.

## Validation and execution

Static manifest validation is safe on every platform:

```powershell
python scripts/validate-realistic-benchmark.py
```

When the pinned source checkout is available:

```powershell
python scripts/validate-realistic-benchmark.py --source-checkout C:\bench\1C-Gitter
```

The scored live command and protected workflow are intentionally explicit because they use a
real model and local 1C. They are added alongside the runner rather than to ordinary PR CI.
