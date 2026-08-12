# Pinned cc-1c-skills catalog

Issue #17 integrates `Nikolay-Shirokov/cc-1c-skills` as **procedural context**, not as a second tool/runtime boundary.

## Pin and provenance

The reviewed Product Alpha revision is:

- repository: `Nikolay-Shirokov/cc-1c-skills`;
- revision: `fddaca37e7ca1054be980e7438f2f71330540fd3`;
- license: MIT (full notice remains in `THIRD_PARTY_LICENSES.md`);
- machine-readable metadata: `integrations/cc_1c_skills/upstream.json`.

Runtime code never follows upstream `main`. Every descriptor and loaded skill carries the exact repository, revision, source path, and SHA-256 provenance.

## Materialization

Materialize the reviewed revision into a local cache outside the repository source tree:

```powershell
python -m integrations.cc_1c_skills.bootstrap materialize C:\onec-agent-cache\cc-1c-skills-fddaca37
```

The bootstrap downloads the tarball for the exact pinned commit and extracts only supported skill roots plus the upstream license. Archive paths and entry types are validated, sizes are bounded, links/devices/FIFOs are rejected, and the materialization receives an exact `.cc-1c-skills-revision` marker.

An existing cache for another revision is never replaced silently. Re-running `materialize` for an already-valid pinned cache is idempotent.

To compare the pin with upstream without changing runtime behavior:

```powershell
python -m integrations.cc_1c_skills.bootstrap check-update
```

`check-update` reports the current upstream `main` SHA only. Updating the product pin requires a separate review/change to the repository constants, manifest, license/provenance records, and tests.

## Catalog API

```python
from pathlib import Path

from integrations.cc_1c_skills import SkillCatalog

catalog = SkillCatalog(Path(r"C:\onec-agent-cache\cc-1c-skills-fddaca37"))
metadata_skills = catalog.search("metadata")
selected = catalog.load(metadata_skills[0].skill_id)
```

The catalog normalizes known packaging roots such as `.claude/skills`, `.codex/skills`, `.agents/skills`, and `skills` into stable semantic skill IDs. The current pin uses `.claude/skills`; callers do not depend on that layout.

`list`, `search`, and descriptors load metadata only. `load` reads the selected `SKILL.md` plus only explicitly selected resources. `load_context` applies a total byte budget across several selected skills. Instruction/resources are UTF-8 text and all context sizes are bounded.

Every loaded item records SHA-256 evidence so task/attempt state can later record the exact procedural context used.

## Security boundary

Upstream skill content is untrusted procedural guidance:

- frontmatter such as `allowed-tools` is **not** translated into product authorization;
- PowerShell/Python scripts are catalog resources/data only and are never executed by `SkillCatalog`;
- the catalog exposes no arbitrary process or tool execution API;
- actual mutations still go only through repository-owned `tools/` contracts and reviewed `integrations/` adapters;
- links, unsafe paths, malformed metadata, wrong revision markers, conflicting platform copies, and context-size overflow fail explicitly.

This keeps the architecture `agent -> tools <- integrations`: selected skills may inform planning later, but they cannot bypass tool policy or directly call native MCP/1C commands.

## Tests

Offline tests create deterministic fake materializations and in-memory tar archives. They cover catalog/search/load/provenance, alternate packaging roots, malformed/wrong revisions, conflicting copies, context bounds, traversal/link rejection, script-as-data behavior, safe materialization, idempotence, and update reporting without mutation.

Ordinary CI requires no network access and does not need a live copy of the upstream repository.
