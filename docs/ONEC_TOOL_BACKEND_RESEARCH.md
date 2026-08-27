# External 1C tool backends: interoperability and licensing research

Status: research decision for Issue #164  
Retrieved/reviewed: 2026-08-27  
Related architecture: Issue #160 (`OneCTools` provider abstraction)

This note is an engineering risk assessment, not legal advice. License terms and hosted-service terms can change after the retrieval date. Product shipping decisions that depend on copyleft boundaries, third-party commercial-use rights, or customer-source rights need review against the then-current terms.

## Decision principles

The core runtime must remain provider-neutral. A third-party tool may supply capabilities, but the repository continues to own:

- semantic capability selection and authorization;
- workspace and mutation containment;
- task state, cancellation and retry policy;
- independent verification and acceptance criteria;
- normalized results, failure categories and evidence;
- provider/version/capability provenance and resume identity;
- cleanup and recovery of the complete effective 1C state.

`agent/` must not depend on vendor MCP tool names, vendor SDK types, absolute 1C paths, or a generic `call_tool(name, json)` surface. MCP transport details belong behind an `integrations/` or tools-layer adapter that maps discovered provider operations to stable `OneCTools` capabilities. Unsupported or ambiguous capability discovery must fail closed.

The recommendations below deliberately separate **technical interoperability** from **commercial/distribution posture**. A documented MCP endpoint proves that an external orchestrator can technically connect; it does not by itself grant redistribution, shared-service, unattended, or commercial rights.

## Decision matrix

| Provider | Programmatic surface | Headless / CI evidence | Distribution / licensing | Customer data / source | Engineering risk | Recommendation |
| --- | --- | --- | --- | --- | --- | --- |
| MCP:RSV Server | Documented local MCP/HTTP server inside EDT; public guide shows MCP clients and tools for metadata, BSL, forms, validation and debugging | External MCP client is supported, but EDT remains the host; current terms support 1C:EDT 2026.1.2 and are explicit about per-workstation/per-person activation | Proprietary paid plugin. One license is one workstation/one physical user. Current terms prohibit providing one license to more than one user, including by RDP, port forwarding, proxying or tunnelling. No redistribution/modification right was found. | Vendor guide states configuration operations are local. Licensing service still processes email/Machine ID and may use cloud services for licensing data. The model chosen by the MCP client can independently receive source/context. | Medium | **Safe only through a separately installed external adapter/process**, with the customer/user separately licensing RSV. Do not bundle, modify, share, proxy as a SaaS capability, or treat one license as a pool. Obtain vendor clarification before unattended/shared-runner product use. |
| CodePilot1C | Documented inbound MCP Host (`127.0.0.1:8765/mcp`) with OAuth 2.1 / optional Bearer; repository also contains a standalone Streamable HTTP MCP client | Repository documents a local E2E flow that launches an isolated EDT test install, starts the MCP host, runs `tools/list`, `qa_inspect` and `qa_run` | Repository is AGPL-3.0. Copying, linking, embedding or shipping modified CodePilot code in a proprietary distribution creates material copyleft/source-offer questions. Standard-protocol process separation is technically cleaner but is not treated here as a legal conclusion. | Primarily local self-hosted plugin flow; any configured LLM provider remains a separate data boundary. MCP bearer/OAuth material must stay outside durable task evidence. | Medium-high | **Research/prototype only** for commercial product integration until counsel confirms the separate-work/distribution model. Preferred future shape is an unmodified, user-installed CodePilot process reached only through the repository's generic MCP adapter. Never copy its implementation into core. |
| 1C:Напарник | Public product docs show an autonomous agent inside 1C:EDT with project search, file read/edit, metadata editing, diagnostics and Git tools. No public, documented external MCP/API or supported headless orchestration surface was found in the reviewed authoritative docs. | Product is described as an EDT plugin plus Internet server components. Public docs reviewed do not establish a supported external CI/service API. | Proprietary license. Current agreement restricts redistribution/components, modification, protection bypass, reverse engineering and use outside the license. | Current agreement says prompts, metadata structure, form contents and program-module contents are sent to rights-holder servers. It also grants the rights-holder a non-exclusive, free, perpetual worldwide license over that material, including adaptation, distribution, public availability and sublicensing for model/product/research purposes. | High | **Insufficient public/licensing information — legal/vendor clarification required.** Do not build an unofficial bridge or automate by reverse engineering. Customer/confidential source should be treated as ineligible by default unless the customer has authority to grant the stated rights and the deployment has explicit legal/privacy approval. |

## MCP:RSV Server

### Confirmed technical surface

The public user guide describes MCP:RSV Server as a 1C:EDT plugin that exposes an MCP server over HTTP, by default on loopback port `8770`. It explicitly documents connections from Claude Code, Cursor, Windsurf, Roo Code, Gemini CLI, Qwen Code and other MCP clients. The guide describes programmatic access to configuration metadata, BSL code, forms, platform help, validation and the EDT debugger. The product site also advertises metadata creation, code editing/review and automated tests.

This is enough to establish **external-orchestrator feasibility**. It is not merely an IDE chatbot feature: an independent MCP client can discover and invoke the server.

The guide also documents remote connectivity examples. That technical possibility must not be confused with licensing permission. The current agreement is the controlling source for the engineering posture below.

### Current licensing constraints

The reviewed agreement is revision 2.3 dated 2026-08-23. It states:

- one license is tied to one workstation/Machine ID and one physical user;
- multiple people need multiple licenses, including terminal/RDP use on one server;
- the user may not give third parties access to the software;
- one license may not be made available to multiple users through RDP, port forwarding, proxying or tunnelling;
- use on several devices under one subscription is prohibited;
- decompilation or modification is prohibited;
- from RSV 7.5.0, the stated supported EDT baseline is 2026.1.2, with 2026.2 under testing and 2025-or-earlier no longer supported.

Therefore a centralized product service that buys one RSV license and exposes it to customers is outside the safe engineering posture. A customer-owned installation, activated for the actual user/workstation and contacted locally by our adapter, avoids that pooling model but still needs vendor clarification if we later want unattended service accounts, shared self-hosted runners, or multi-user terminal deployments.

### Data boundary

The public guide says configuration code is processed locally by the EDT plugin and is not sent to an RSV SaaS intermediary. The privacy policy covers licensing/site information such as email, Machine ID, IP/browser data and cloud use for personal-data processing. This does **not** mean the complete product path is offline: a third-party LLM client/provider connected to MCP can still send selected source/context to its own service. Our provider configuration and evidence model must represent the model boundary separately from the RSV boundary.

### Adapter posture

If productized after vendor clarification, RSV should be a separately installed provider:

1. Customer installs a supported EDT and RSV version under its own license.
2. Repository adapter connects to the customer-local MCP endpoint.
3. Adapter discovers tools/capabilities and maps them to stable semantic `OneCTools` capabilities.
4. Repository policy authorizes each semantic operation; provider claims never expand mutation scope.
5. Repository-owned verification independently checks the resulting source/TEST state.
6. Evidence records provider identity/version/capabilities but never activation codes or private MCP/model credentials.

Do not redistribute the RSV archive, activation material or proprietary implementation.

## CodePilot1C

### Confirmed technical surface

The public `ondysss/codepilot1c-edt` repository documents an **Inbound MCP Host** for Claude Code, Cursor and Codex. The default endpoint is `http://127.0.0.1:8765/mcp`; authentication is OAuth 2.1 with an optional static Bearer fallback for clients that do not support OAuth.

The repository also documents a local E2E path that builds the plugin, updates an isolated EDT installation, launches EDT with the MCP host, performs MCP `tools/list`, then runs QA inspection/execution calls. That is materially stronger evidence for headless/CI experimentation than UI marketing alone.

A separate repository module documents a platform-neutral Streamable HTTP MCP client. We should **not copy that code**. Its existence only confirms that a process boundary over standard MCP is a first-class project design.

### AGPL-3.0 implications by integration model

The repository identifies its license as GNU AGPL v3. Engineering consequences depend on how a future product uses it:

| Integration model | Posture |
| --- | --- |
| Copy CodePilot source/classes into this repository or link it into the proprietary runtime | **Do not do this** without an explicit compatible distribution decision. It directly couples our distributed work to AGPL code. |
| Fork/modify CodePilot and expose the modified program to users over a network | AGPL section 13 is directly relevant to the modified program's corresponding-source offer. Requires legal/distribution planning. |
| Bundle an unmodified CodePilot executable/plugin in our installer and orchestrate it as a child process | Still a distribution and aggregation/coupling question. Do not assume process separation alone resolves obligations; counsel required. |
| User independently installs unmodified CodePilot; our code speaks standard MCP to the local process and contains no copied CodePilot implementation/schema | Technically the cleanest separation. Still obtain counsel before calling the commercial distribution model approved. |
| Test our generic adapter against a repository-owned mock MCP server without CodePilot code | Low-risk interoperability work and the recommended first prototype. |

The note intentionally does not declare that sockets/MCP automatically make two programs separate works. That is a legal conclusion dependent on facts beyond this research issue.

### Recommended prototype scope

CodePilot is a good **protocol-level prototype target**, but not yet a production dependency:

- first validate the generic adapter against our own deterministic mock MCP server;
- optionally perform a read-only `initialize` / `tools/list` smoke against a developer-installed CodePilot checkout under its license;
- do not vendor its source, copy its client, or pin CodePilot as an install dependency;
- do not let its native tool names cross into planner/task-state schemas;
- separately record backend identity/version and a bounded capability digest in provenance;
- require normal repository-owned workspace containment and 1C verification for every mutation test.

A commercial shipping decision remains blocked on legal review of the exact packaging/process model.

## 1C:Напарник / 1C Assistant

### Confirmed product capabilities

Official product documentation describes 1C:Напарник as an intelligent assistant and autonomous agent inside 1C:EDT. The public feature set includes project/metadata/file search, reading files, planning/subtasks, localized edits and refactoring, marker-based diagnostics/autofix, Git operations, and creation/modification of metadata through the agent UI.

That establishes useful **feature capability**, but not external interoperability. In the official home page, support guide and user agreement reviewed on 2026-08-27, no documented external MCP endpoint, public tool API, service API, supported automation CLI, or service-account/headless contract was found. Absence from those documents is not proof that no private/partner API exists; it is why the recommendation is to ask the vendor rather than reverse engineer the plugin.

### Data and license terms are a product boundary

The current user agreement says the product includes an EDT plugin and Internet-hosted server components and requires continuous Internet access. It further states that use automatically transmits information including:

- prompt texts;
- metadata structure;
- form contents;
- program-module contents;
- configuration name/version, IP and product-usage/technical information.

The agreement also states that the licensee grants the rights-holder a non-exclusive, free, **perpetual worldwide** license over prompts, metadata structure, forms and modules, with rights including reproduction, adaptation/derivative works, distribution/public availability, and sublicensing to employees/contractors for AI model improvement/training, product development and research.

This is not a minor telemetry consideration. A product that processes customer configuration must know whether the customer is legally able and willing to grant those rights. Our default enterprise safety posture therefore cannot silently route customer source through 1C:Напарник.

The agreement additionally restricts redistribution/components, modification, protection bypass, reverse engineering and use outside the license. It notes that bot/scanner behavior which intentionally creates elevated server load can lead to blocking. Those clauses reinforce the requirement for an official automation contract before any autonomous integration.

### Vendor/legal questions required before reconsideration

Ask 1C/1C-Soft for written clarification on:

1. Is there a supported external API/MCP/CLI for third-party autonomous orchestrators?
2. Is unattended/headless execution permitted, and is a service-account or CI license offered?
3. What rate/turn/tool limits apply to automated clients?
4. What stable result/error/evidence schemas are exposed?
5. Can enterprise customers opt out of training/product-development rights or use a DPA/private processing mode with materially different source terms?
6. What retention, regional processing and subprocessors apply to source/configuration content?
7. Can third-party commercial products invoke the service without redistributing or modifying it, and under what contract?

Until those answers exist, do not prototype against private endpoints, browser automation or internal plugin APIs.

## Proposed minimal provider boundary for Issue #160

The provider contract should be capability-oriented, not an MCP mirror. Conceptually an adapter needs only four responsibilities:

1. **Describe** — return immutable backend identity/version and explicitly discovered semantic capabilities.
2. **Prepare** — validate environment prerequisites and bind the provider to the repository-authorized workspace/TEST state without increasing authority.
3. **Execute** — translate one typed semantic request to provider-specific transport and return a normalized result with bounded diagnostics.
4. **Close** — cancel/close provider sessions and report cleanup outcome without leaking secrets.

Examples of semantic capability families remain those in Issue #160: project/configuration discovery, BSL analysis/editing, metadata mutation, managed-form operations, load/update/check, Enterprise/debug/test operations, extension operations, and diff/evidence extraction.

The adapter must not be accepted merely because `tools/list` returns a similarly named command. Capability admission should bind at least:

- backend/version identity;
- exact capability and operation mode (read-only vs mutation);
- required EDT/platform prerequisites;
- workspace/TEST containment support;
- cancellation/timeout behavior;
- evidence/result normalization version.

Unknown capabilities return a structured blocked result. There is no “best effort” fallback to an arbitrary vendor tool name.

Provider failures must remain distinguishable from planner/model/verifier failures. Provider success is never acceptance: mutations are re-read and independently verified by repository-owned tooling against the expected task state.

## Low-risk interoperability prototype

The first prototype should test our architecture, not a vendor license:

### Phase A — deterministic mock MCP adapter

Create a repository-owned mock MCP server in tests that implements only the minimum standard MCP lifecycle needed by the adapter and exposes synthetic read-only and mutation-like tools. Do not copy RSV/CodePilot schemas or implementation code.

Prove:

- capability discovery is explicit and fail-closed;
- vendor-like tool names never reach planner/task-state/public contracts;
- unknown/missing/changed tools produce a structured backend-unavailable/unsupported result;
- timeouts, cancellation, malformed responses and disconnects are classified as backend failures;
- backend identity/version/capability digest is durable in attempt/final provenance;
- mutation authority cannot exceed the repository workspace policy;
- provider “success” still requires independent repository verification;
- resume rejects or reconciles a behavior-significant backend/version change.

### Phase B — optional read-only installation smoke

After Phase A, allow a developer to point the generic adapter at a **separately installed, properly licensed** RSV instance or a developer-installed CodePilot instance and perform only protocol initialization/capability discovery. This smoke is opt-in, non-release-blocking and must not require third-party binaries in the repository or CI image.

Any mutation experiment must use disposable TEST state and the same independent verification/cleanup rules as other real-1C work.

This prototype is compatible with Issue #160 because no third-party provider becomes mandatory and the contract is validated with a deterministic repository-owned alternate implementation.

## Open risks and follow-up decisions

- **RSV unattended/commercial automation:** ask the licensor whether a separately licensed single-user installation may be driven unattended by the same user's local product and what license applies to CI/service accounts.
- **RSV remote guide vs license wording:** technical documentation shows port-forward/tunnel setups, while the current agreement expressly prohibits using one license to give more than one user access through those mechanisms. Treat licensing terms as controlling and seek clarification for any remote product topology.
- **CodePilot AGPL commercial boundary:** obtain counsel on the exact packaging/install/process topology before shipping any integration; keep implementation completely external until then.
- **CodePilot API stability:** MCP/tool schemas are upstream contracts. Capability discovery and version provenance must tolerate removal/rename by blocking rather than silently changing semantics.
- **1C:Напарник external API:** vendor confirmation is required; no unsupported reverse engineering.
- **1C:Напарник source rights/privacy:** enterprise/product use needs an explicit customer/legal decision about the current server transmission and perpetual source-content license terms.
- **All providers:** provider/version changes can alter behavior and therefore belong in benchmark identity and durable attempt provenance when a provider is enabled.

## Sources

Authoritative/current sources were preferred. Community posts and marketing claims were not used as proof of an external API.

### MCP:RSV Server

- Product/technical overview: https://prepod2003.github.io/edt-ai-1c/
- User guide / MCP configuration: https://prepod2003.github.io/edt-ai-1c/guide.html
- Current user agreement, revision 2.3 dated 2026-08-23: https://prepod2003.github.io/edt-ai-1c/terms.html
- Privacy policy: https://prepod2003.github.io/edt-ai-1c/privacy.html

### CodePilot1C

- Upstream repository and technical README: https://github.com/ondysss/codepilot1c-edt
- AGPL-3.0 license text in the upstream repository: https://github.com/ondysss/codepilot1c-edt/blob/main/LICENSE
- Standalone MCP client documentation: https://github.com/ondysss/codepilot1c-edt/blob/main/runtime/codepilot-runtime-mcp-client/README.md

### 1C:Напарник

- Official product page: https://code.1c.ai/
- Official user/support guide: https://code.1c.ai/support/
- Current user agreement: https://code.1c.ai/user_agreement/
