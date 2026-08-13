# Targeted 1C discovery

Issue #23 adds the product-owned read-only discovery layer used before planning. The
core lives under `agent/discovery/` and depends only on the stable `OneCTools`
contract.

Discovery calls only `search_code` and `read_text`. It never invokes workspace or
infobase mutation. Because `dump_objects` is workspace-mutating in the current
contract, any targeted materialization is an explicit composition step before the
`DiscoveryEngine` receives its source-backed tools instance.

The versioned request/result records task goal, deduplicated search terms, ranked
candidates, explicit selection reasons, selected skill IDs, unresolved questions,
source/help snippets and deterministic count/byte/token budgets. Source snippets
carry origin, revision, path, SHA-256 and line range. External skill/help context
requires pinned SHA-256 provenance and exact duplicates are removed.

Paths are normalized into semantic 1C resources across main and extension layers.
Direct common-module expansion is bounded and carries a
`direct-reference:<source-path>` reason. Same-name resources across layers and
similarly named candidates remain explicit instead of being guessed as certain.

Source evidence is assembled before optional help so help cannot consume the
budget needed for authoritative source context. Task goal and search terms remain
intact when snippet budgets truncate context.

The opt-in `integration and onec` test materializes the exact pinned `1C_mcp`
runtime and uses the package-exported hardened `OneCMcpTools.search_code/read_text`
mapping against the repository-controlled #1 fixture. It asserts that the relevant
module is selected while the unrelated fixture module is excluded. Mutation
capabilities remain unavailable in that discovery-only composition.
