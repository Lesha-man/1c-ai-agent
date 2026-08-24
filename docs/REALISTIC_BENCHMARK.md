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

Candidate checkout/dependency installation runs first on an isolated GitHub-hosted Windows runner
with no provider credentials. The self-hosted Windows job checks out candidate content without
executing it, loads trusted policy/runtime from the pinned `main` workflow SHA, and prepares
`owner-real-cf` in a fresh disposable TEST. Trusted steps run CREATEINFOBASE, `/LoadCfg`,
`/UpdateDBCfg`, `/CheckConfig`, a hierarchical dump and integrity validation. Run-owned
prepared source, TEST, runtime and diagnostics are cleaned on success and failure.

The unpaid workflow has no provider secrets, paid broker or candidate benchmark model loop. PR
feedback is limited to the exact candidate SHA, pass/fail, safe phase/category and run URL. Paid
execution remains a separate explicitly owner-authorized `Realistic 1C Paid Benchmark` dispatch
with its existing budget bounds.
