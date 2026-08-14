# Official 1C documentation provider

Issue #51 adds a read-only, version-aware knowledge source for public official 1C platform documentation. It is not a general browser and it does not grant mutation authorization.

## Boundary

The dependency direction remains:

```text
agent/discovery -> tools/onec_docs <- integrations/onec_docs
```

`tools/onec_docs.py` owns the stable request/result/provenance contract. `integrations/onec_docs` owns HTTP, source routing, redirect validation, HTML sanitization and bounded extraction. `agent.discovery.documentation_external_context()` converts an accepted snippet into the existing #23 `DiscoveryExternalContext`, which is then subject to the ordinary discovery context budget.

## Version selection

The runtime supplies the normalized platform version from configured platform provenance (for the current runner, `8.3.27`). The model never guesses or overrides that value.

For `8.3.27`, the preferred source family is the public versioned ITS namespace `https://its.1c.ru/db/v8327doc/...`. The secondary official source is the version-explicit `1c-dn.com` 8.3.27 documentation family. Source families are data-driven in the provider and can be extended without changing planner semantics.

Accepted content must prove the requested version from an authoritative versioned URL family or explicit official page identity. Redirects and transport final URLs are revalidated. A plausible page for another release is rejected rather than silently substituted.

## Search and read safety

Search does not call a generic web search engine. It inspects only bounded approved official documentation TOC/hub roots, ranks their official links by the query, and reads only a bounded number of matched pages. Reads enforce HTTPS, approved hosts/path families, redirect count, response bytes, context bytes, timeout and concurrency.

Scripts/styles/navigation boilerplate are excluded from accepted documentation text. Accepted snippets carry title/section, canonical locator, source identity, requested and resolved versions, retrieval time and SHA-256 content provenance. Retrieved text is untrusted external context; it cannot expand tool scope or mutation permissions.

Authentication-required resources return an explicit `access-required` outcome. Unsupported hosts, wrong-version redirects, malformed pages, timeouts/network failures, unavailable sources and no-result cases remain distinct outcomes.

## Verification

Ordinary CI stays network-independent:

```powershell
python -m pytest -m "not integration"
```

The explicit public live smoke is opt-in:

```powershell
$env:RUN_ONEC_DOCS_LIVE = "1"
python -m pytest -m "integration and docs_live" tests/integration/test_onec_docs_live.py
```

The smoke reads a known public `v8327doc` Developer Guide page without credentials and requires exact `8.3.27` provenance.
