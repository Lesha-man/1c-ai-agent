# Third-party software

The project integrates and derives small test artifacts from third-party/open-source components. Exact revisions are recorded so real 1C behavior remains reproducible.

## Nikolay-Shirokov/cc-1c-skills

- Repository: `Nikolay-Shirokov/cc-1c-skills`
- Pinned/reviewed revision: `fddaca37e7ca1054be980e7438f2f71330540fd3`
- License: MIT
- Issue #1 provenance: `fixtures/onec/TestConfiguration` derives its XML scaffold from `tests/skills/cases/subsystem-edit/fixtures/lf-subsystem` at that revision. The fixture's target BSL content/server flag are adapted for this repository's deterministic round-trip.
- Issue #17 runtime provenance: the provider-neutral catalog/materializer uses the same reviewed revision, materializes only supported skill roots plus the license, records exact repository/revision/path/SHA-256 provenance, and never treats upstream scripts or `allowed-tools` metadata as execution authorization. See `integrations/cc_1c_skills/upstream.json` and `docs/CC_1C_SKILLS.md`.

MIT License

Copyright (c) 2025-2026 Nick Shirokov

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## Adam-Rubinstein/1C_mcp

- Repository: `Adam-Rubinstein/1C_mcp`
- Reviewed revision for Issue #1 partial dump/load semantics: `a838104bd9ed0083892fc5519d09662b821edeff`
- License: MIT
- Issue #1 does not vendor its runtime code; the revision is recorded because its proven Designer list-file dump/load behavior informed the bootstrap integration contract. A later adapter Issue may bundle/install it and must preserve the upstream license notice at the exact revision selected then.

MIT License

Copyright (c) 2026

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
