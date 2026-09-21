# Enterprise acceptance test runtime

Issue #21 adds a development/test-only 1C:Enterprise acceptance path behind
`OneCTools.run_test`. It uses the pinned `cc-1c-skills` web publication and
Playwright scripts; no upstream command names are exposed through the stable tool
contract.

The model-facing acceptance contract exposes only repository-owned semantic actions. For a
supported Catalog/Document create-form check, `open-object-create-form` accepts the grounded
configuration-object identity and the Enterprise adapter owns the fixed create-command interaction.
Opening a create form is conservatively classified as `MAY_COMMIT` because 1C form initialization
and open handlers can have business-side effects; any ambiguous post-start outcome therefore
requires UNKNOWN-state reconciliation. The generic `click-element` primitive remains available
only to repository-authored compatibility scenarios and is not accepted from model-planned
scenarios. The model-facing `set-field-value` action is limited to the exact repository-validated
managed-form control identity; the adapter
resolves the live 1C input, fills the bounded value, moves focus, and re-reads semantic form state
before reporting the step as passed. Field input is conservatively classified as `MAY_COMMIT`
because 1C change handlers may have side effects; timeout/cancellation after it starts therefore
requires UNKNOWN-state reconciliation rather than blind replay. A grounded `open-command` step is model-facing only in an explicit command-panel
context established by `navigate-section`, after `assert-command-present` attests the same
visible function-panel command target. This matches the pinned provider API: `getCommands()`
returns grouped visible command labels and `openCommand()` opens a function-panel command, not
a button on the active object form. It conservatively derives `MAY_COMMIT` for the whole
scenario. Successful execution
is treated as a known mutating verification, while ambiguous post-start outcomes must be reconciled
on a fresh disposable TEST before retry. Model-planned scenario identity is derived by the repository
from the verification ID, plan revision, and complete semantic scenario content, so replanning or a
semantic target/expectation change cannot reuse a stale browser PASS. Candidate mutations are
separately guarded by the current-attempt/final-state evidence bindings.

The browser contract proves semantic UI observations only. Each compiled semantic action/assertion
is additionally bounded by a repository-owned 60-second step timeout inside the overall scenario
deadline; a timed-out mutating command remains mutation-ambiguous and follows fresh-TEST
reconciliation. When acceptance explicitly requires persisted business state after
save/reopen/restart, the current runtime has no independent executable business-state assertion and
therefore fails closed instead of treating a UI-only observation as authoritative persistence proof.

## Disposable real-1C loop

The real integration test performs this sequence on the Windows 1C runner:

1. create a fresh file infobase;
2. load `fixtures/onec/TestConfiguration`;
3. run `UpdateDBCfg` and verify the native result;
4. prepare a run-owned web-test runtime;
5. publish only that disposable infobase;
6. execute a structured PASS scenario including a real section command-panel attestation/open,
   managed create-form navigation, field input and value assertion, plus a controlled failed assertion;
7. verify structured JSON evidence;
8. close Chromium gracefully, stop only the exact run-owned Apache process, and
   remove the disposable run tree.

Read-only semantic scenarios remain the default, while create-form opening, field input, and
repository-bounded semantic commands run as `MAY_COMMIT` only inside the owned disposable TEST and
use UNKNOWN/reconciliation rules on ambiguous post-start outcomes. The backend reports assertion failures separately from
publication/browser/runtime/protocol failures. Native child stdout/stderr is retained
as bounded repository-owned diagnostics on startup, timeout, cancellation and browser
process failures. Evidence filenames include the original scenario digest plus a
per-attempt nonce, so retries and scenario IDs that sanitize to the same filename do
not overwrite each other. A scenario that requests `SCREENSHOT_ON_FAILURE` must
produce durable screenshot evidence for assertion/application failures.

A successful assertion sequence is not considered successful when cleanup cannot be
confirmed. If a scenario has already failed, an additional cleanup failure is retained
without hiding the primary failure.

## Isolation and process ownership

All paths that are required to stay inside the disposable run root are checked both
lexically and through their existing parent chain; symlink/junction/reparse ancestors
are rejected before use. The pinned browser runtime is then hardened before execution:
publication binds only to loopback, Chromium runs headless with GPU and host-profile
extension loading disabled, and upstream Chromium `SIGKILL` fallbacks are removed.
After `browser.close()` the backend only waits for run-owned Chromium processes to
exit; normal cleanup never force-kills Chromium. Apache cleanup remains scoped to the
exact run-owned `httpd.exe` path.

Windows child commands run through a uniquely named Job Object wrapper. The Job Object
has no kill-on-close policy, so successful commands keep the existing graceful
lifecycle (including the run-owned Apache publication). Only timeout/cancellation uses
`TerminateJobObject`, and termination is confirmed only after the exact owned job has
zero active processes. This prevents descendants from being orphaned without
reintroducing broad process-name or `taskkill /T` cleanup.

After each scenario, the two hardened web scripts are restored byte-for-byte from the
pinned `cc-1c-skills` materialization. A later scenario therefore has to pass the same
strict source-provenance check again. Failed restoration remains an unconfirmed cleanup
state and is retried by `close()`.

## Reproducible runtime bootstrap

`scripts/ci/prepare-enterprise-web-test.ps1` is the stable bootstrap entrypoint used by
real acceptance tests. It first tries to restore a persistent verified runtime cache on
the self-hosted runner. On a cache miss it delegates to the reviewed byte-for-byte
bootstrap implementation in `prepare-enterprise-web-test-uncached.ps1`, then publishes
the resulting pinned runtime atomically for later disposable runs.

The cache key is derived only from repository-owned bootstrap/pin sources. The cached
`cc-1c-skills` and `enterprise-runtime` trees carry a full content digest; symlinks,
junctions, reparse points, unsupported entries, partial copies and digest mismatches
are rejected. A caller that already materialized `cc-1c-skills` may reuse the cache
only when that complete component tree matches the cached pinned tree exactly.
`enterprise-runtime` itself must still be absent before restore. Every acceptance run
receives its own verified copy, so browser hardening and cleanup never mutate the
persistent cache.

The uncached implementation materializes the repository's exact `cc-1c-skills`
revision, then builds the run-owned runtime from pinned inputs:

- Node.js `22.18.0` Win64 portable ZIP, SHA-256
  `c95d8a7e1c99e669cc08c9f1176e068c1f50847c37908fcb8c35b62482366511`;
- Playwright `1.56.1`. The reviewed upstream lock is required to contain its expected
  `1.58.2` resolution before repository bootstrap rewrites it to the exact supported
  `1.56.1` package/integrity pins and runs `npm ci`; Chromium is installed into the
  run-owned browser directory;
- Apache Lounge `2.4.68-260617` Win64 VS18 ZIP, SHA-256
  `eac38a9f8d21b6ba0817cd1576a3d291cc771afd3c6a210d120bdea6f4aa4aeb`.

The backend executes the exact `enterprise-runtime/node/node.exe`; host `node.exe` on
`PATH` is never selected. The run-owned Node directory is prepended only to the
allowlisted child environment for any downstream tool lookup.

Cold-cache HTTPS downloads remain bounded and digest-pinned. Transient connection
failures use multiple bounded connection attempts rather than allowing one connect to
consume the entire download deadline; a completed archive is still accepted only when
its repository-pinned SHA-256 matches. After a successful cold build, later runs reuse
the verified local cache and do not need to redownload the browser runtime merely to
execute another acceptance scenario. Apache is copied per run and its `ServerRoot` is
rewritten to that run-owned copy before publication. The bootstrap never installs
system-wide Node, browser, or Apache components.

The Windows runner provides the licensed 1C platform and Windows PowerShell. For web
publication, that configured 1C installation must include the **Web server extension**
so its `bin` directory contains `wsap24.dll`; this licensed platform component is not
downloaded or installed by repository bootstrap code. No customer infobase, customer
secrets, or production publication is used.

## Running

The required gate is the existing real-1C marker selection:

```powershell
python -m pytest -m "integration and onec" -v
```

`CI_RESULTS_DIR` may point outside the disposable run tree to retain native 1C and
bootstrap diagnostics as CI artifacts. Structured and screenshot evidence is bounded,
hashed, identity-checked, and validated to remain under its configured evidence root.
