from __future__ import annotations

from tools.onec_docs import DocumentationSnippet

from .model import DiscoveryExternalContext, DiscoveryProvenance, DiscoverySourceKind


def documentation_external_context(
    snippet: DocumentationSnippet,
    *,
    reason: str,
) -> DiscoveryExternalContext:
    """Convert normalized official documentation to the existing untrusted discovery seam."""
    locator = snippet.canonical_locator
    revision = f"1c-platform-{snippet.resolved_version}"
    return DiscoveryExternalContext(
        context_id=f"onec-docs:{snippet.content_sha256[:24]}",
        kind=DiscoverySourceKind.PLATFORM_HELP,
        text=snippet.text,
        provenance=DiscoveryProvenance(
            origin=f"official-docs:{snippet.source.value}",
            revision=revision,
            path=f"{locator}#{snippet.section}",
            sha256=snippet.content_sha256,
        ),
        reason=reason,
        truncated=snippet.truncated,
    )


__all__ = ["documentation_external_context"]
