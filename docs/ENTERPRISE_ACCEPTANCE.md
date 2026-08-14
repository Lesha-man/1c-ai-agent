# Enterprise acceptance test runtime

Issue #21 adds a development/test-only 1C:Enterprise acceptance path behind
`OneCTools.run_test`. It uses the pinned `cc-1c-skills` web publication and
Playwright scripts; no upstream command names are exposed through the stable tool
contract.

## Disposable real-1C loop

The real integration test performs this sequence on the Windows 1C runner:

1. create a fresh file infobase;
2. load `fixtures/onec/TestConfiguration`;
3. run `UpdateDBCfg` and verify the native result;
4. prepare a run-owned web-test runtime;
5. publish only that disposable infobase;
6. execute a structured PASS scenario and a controlled failed assertion;
7. verify structured JSON evidence;
8. close Chromium gracefully, stop only the exact run-owned Apache process, and
   remove the disposable run tree.

The backend is read-only for the MVP. It reports assertion failures separately from
publication/browser/runtime/protocol failures. A successful assertion sequence is
not considered successful when cleanup cannot be confirmed. If a scenario has
already failed, an additional cleanup failure is retained as a bounded diagnostic
without hiding the primary failure.

The pinned browser runtime is hardened before execution: publication binds only to
loopback, Chromium runs headless with GPU and host-profile extension loading
disabled, and upstream Chromium `SIGKILL` fallbacks are removed. After
`browser.close()` the backend only waits for run-owned Chromium processes to exit;
it never force-kills browser processes. Apache cleanup remains scoped to the exact
run-owned `httpd.exe` path. After cleanup, the two hardened web scripts are restored
byte-for-byte from the pinned `cc-1c-skills` materialization so a later scenario
must pass the same strict source-provenance check before it can execute.

## Reproducible runtime bootstrap

`scripts/ci/prepare-enterprise-web-test.ps1` is the only bootstrap used by the
real acceptance integration test. It materializes the repository's exact
`cc-1c-skills` revision, then builds a run-owned runtime from pinned inputs:

- Node.js `22.18.0` Win64 portable ZIP, SHA-256
  `c95d8a7e1c99e669cc08c9f1176e068c1f50847c37908fcb8c35b62482366511`;
- Playwright `1.58.2` from the pinned upstream `package-lock.json`, installed with
  `npm ci`, with Chromium installed into the run-owned browser directory;
- Apache Lounge `2.4.68-260617` Win64 VS18 ZIP, SHA-256
  `eac38a9f8d21b6ba0817cd1576a3d291cc771afd3c6a210d120bdea6f4aa4aeb`.

Downloads are rejected if the archive digest differs. Apache is copied per run and
its `ServerRoot` is rewritten to that run-owned copy before publication. The
bootstrap never installs system-wide Node, browser, or Apache components.

The Windows runner provides the licensed 1C platform and Windows PowerShell. For
web publication, that configured 1C installation must include the **Web server
extension** so its `bin` directory contains `wsap24.dll`; this licensed platform
component is not downloaded or installed by repository bootstrap code. A missing
`wsap24.dll` is reported as an unavailable Enterprise web-test capability, not as
an invalid scenario or browser failure. No customer infobase, customer secrets, or
production publication is used.

## Running

The required gate is the existing real-1C marker selection:

```powershell
python -m pytest -m "integration and onec" -v
```

`CI_RESULTS_DIR` may point outside the disposable run tree to retain native 1C and
bootstrap diagnostics as CI artifacts. Structured acceptance evidence is bounded,
hashed, and validated to remain under its configured evidence root.
