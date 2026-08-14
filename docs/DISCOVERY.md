# Targeted 1C discovery

Issue #23 adds the product-owned discovery layer before planning. The core under
`agent/discovery/` depends only on the stable `OneCTools` contract and calls only
`search_code` and `read_text`; targeted materialization remains an explicit
composition step outside discovery.

The versioned bundle preserves ranked candidates, exact source/help provenance,
unresolved ambiguity and bounded structured read/search failures. Failure evidence
keeps semantic operation, status, failure kind, retryability and bounded message.
Cancellation stops later discovery tool calls.

Resource resolution follows the repository-owned adapter grammar. Root module files
remain specific in `SourcePath`, while semantic targets stay at the parent metadata
object. Forms, commands and templates use `Form.<name>`, `Command.<name>` and
`Template.<name>`. Child files of the same metadata root are not competing objects;
the same root in main and extension layers remains ambiguous.

Direct common-module references are verified by bounded search before a layer is
selected, even when one same-named candidate was already seen. Results are cached
per identifier. BSL comments and strings are ignored during dependency extraction.

Source evidence is assembled before optional help. Stale search lines are clamped
to the current snapshot, and truncated external snippets receive a matching shorter
provenance line range. External skill/help context requires pinned SHA-256
provenance.

The opt-in `integration and onec` test uses the hardened mapped
`OneCMcpTools.search_code/read_text` path against the repository-controlled #1
fixture with mutation capabilities unavailable.
