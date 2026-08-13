# Targeted 1C discovery

Issue #23 introduces the product-owned read-only discovery layer used before planning.
The discovery core lives under `agent/discovery/` and depends only on the stable
`OneCTools` contract.

## Boundary

Discovery may call only semantic read capabilities:

- `search_code` to collect bounded candidate hits;
- `read_text` to assemble source snippets for selected candidates.

It never calls `write_text`, `load_changes`, `update_database`, `run_test`, or a
provider/native MCP tool name. `dump_objects` is intentionally not invoked inside
the discovery core because the current `OneCTools` contract classifies it as a
workspace mutation. If composition needs a targeted dump to create a clean source
workspace, that explicit preparation happens outside discovery before the
`DiscoveryEngine` receives the workspace-backed `OneCTools` instance.

## Versioned request/result

`DiscoveryRequest` carries the task goal, deduplicated search terms, optional
externally assembled skill/platform/help context, and deterministic budgets.
`DiscoveryBundle` records schema version, ranked candidates, source/help snippets,
selected skill IDs, unresolved questions, byte/token usage and truncation reasons.

Every source snippet records exact origin, source revision, path, SHA-256 and line
range. External skill/help context must also carry pinned SHA-256 provenance. Exact
duplicate external items are removed before assembly.

## Candidate resolution and dependency expansion

Repository source paths are normalized into semantic resources such as
`Document.X.ObjectModule`, `CommonModule.X.Module`, managed form modules, and
main/extension layers. Search hits are deterministically deduplicated and ranked.

BSL candidates may expand direct common-module references only with an explicit
`direct-reference:<source-path>` reason. Expansion is bounded by dependency depth,
query count and candidate count. If the same common module exists in multiple
configuration layers, discovery records the ambiguity instead of choosing one.
Broad or similarly named search matches also remain explicit through candidate
`ambiguous` flags and unresolved questions.

## Context budgets

Source evidence is assembled before optional help so help text cannot starve the
source needed for planning. Per-snippet bytes, total bytes, estimated tokens and
snippet counts are hard bounds. Task goal and search terms remain intact in the
bundle even when source/help snippets are truncated.

The byte/token counters describe snippet payloads, not serialization overhead for
the surrounding dataclasses.

## Verification

Unit tests cover direct matches, indirect common-module dependencies,
main/extension ambiguity, missing source, resource resolution, external provenance
and deterministic truncation. The opt-in `integration and onec` fixture test runs
the same discovery engine against the repository-controlled #1 configuration
source and asserts that the relevant module is read while an unrelated fixture
module is not.
