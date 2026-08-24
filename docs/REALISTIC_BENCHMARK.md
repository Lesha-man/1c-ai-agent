# Realistic benchmark

## Agent-triggerable unpaid preflight

An owner can request the non-paid preparation boundary for an open same-repository PR by posting:

```text
/realistic-preflight <lowercase-full-40-hex-PR-head>
```

The command is accepted only from the repository owner and only when the supplied SHA is the PR's
exact current head. GitHub loads the trusted `issue_comment` workflow from the current
default-branch `main`, never from candidate workflow code. The workflow pins that exact `main`
SHA and rechecks both it and the PR head immediately before private-source access and again before
publishing the result. Native branch protection is not required, which keeps this path available
for a private repository on GitHub Free. Forks, closed PRs, non-PR comments, malformed commands,
stale SHAs and a changed trusted `main` cannot reach the private CF.

Every preflight job runs on the local labelled self-hosted Windows runner; GitHub-hosted runners
are not used. Authorization requires a successful exact-head CI run and verifies that the
candidate preserved the trusted `.github/workflows/ci.yml` definition. The preflight then checks
out candidate content as non-executed data, loads trusted policy/runtime from the pinned `main`
workflow SHA, and prepares `owner-real-cf` in a fresh disposable TEST. Trusted steps run
CREATEINFOBASE, `/LoadCfg`, `/UpdateDBCfg`, `/CheckConfig`, a hierarchical dump and integrity
validation. Run-owned prepared source, TEST, runtime and diagnostics are cleaned on success and
failure.

The unpaid workflow has no provider secrets, paid broker or candidate benchmark model loop. As
soon as local authorization begins, a pending status on the candidate commit exposes the run URL
before fallible PR, default-branch and CI attestation calls. Authorization errors and the final
report update the same `realistic-preflight/local` status with only pass/fail, safe phase/category
and run URL. This avoids making PR-comment permission a prerequisite for local execution and lets
coding agents discover the run from the already-known candidate SHA. Paid execution remains a
separate explicitly owner-authorized `Realistic 1C Paid Benchmark` dispatch with its existing
budget bounds.
