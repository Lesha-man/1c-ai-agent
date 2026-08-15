# Golden 1C Development Pack

Issue #31 defines a small repository-owned benchmark for Product Alpha. It is deliberately
not a leaderboard corpus: every task starts from the same deterministic disposable fixture,
has a realistic user request, semantic mutation bounds, an independent hidden oracle and an
explicit cleanup contract.

## Layout

- `tests/golden/data/tasks.json` is the context that a benchmark runner may expose to the
  product agent.
- `tests/golden/data/oracles.json` is benchmark-owned acceptance data. Do not include it in
  model context.
- `tests/golden/data/coverage.json` reports active and not-yet-supported task families.
- `tests/golden/data/manifest.json` versions the pack and fixture and maps capabilities to
  their owning Issues.
- `tests/golden/pack.py` validates the pack, enforces mutation scopes and materializes fresh
  fixture copies outside the repository.
- `tests/golden/protection.py` fingerprints task/oracle/fixture source before a product-agent
  run and verifies it remained unchanged afterward.
- `scripts/validate-golden-pack.py` is the command-line validator/materializer.

The checked-in `fixtures/onec/TestConfiguration` is immutable benchmark source. A run edits
only a fresh copy created outside the repository. The run copy contains `.golden-run.json`
with the exact pack/fixture/task versions, baseline digest and mutation rules.

## Validation

```powershell
python scripts/validate-golden-pack.py
python -m pytest tests/golden -q
```

To construct an eligible task environment:

```powershell
python scripts/validate-golden-pack.py `
  --materialize code-business-rule `
  --destination C:\temp\onec-golden-business
```

The destination must not already exist and must be outside the repository. This makes tasks
independent and prevents a product-agent run from editing the benchmark task/oracle/source
files to make itself pass.

## Eligibility

Eligibility is data, not a failed score. The current merged capabilities activate
`code-business-rule`, `code-derived-value`, `discovery-indirect-module`,
`retry-designer-failure`, and `retry-enterprise-failure`. The retry, Enterprise-acceptance
and cleanup/recovery coverage families became active when Issue #27 merged. Metadata, form
and mixed tasks remain `not-supported-yet` until their owning capability Issues merge.

When capabilities change, update the versioned manifest and coverage data rather than
weakening an oracle. A successful write/load command is never sufficient acceptance:
eligible tasks require independent source semantics plus Designer or Enterprise evidence,
and every oracle includes a negative/control assertion.
