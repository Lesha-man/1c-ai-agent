from agent.discovery.context import assemble_context, source_excerpt
from agent.discovery.model import (
    DiscoveryBudget,
    DiscoveryExternalContext,
    DiscoveryProvenance,
    DiscoverySourceKind,
)


def test_stale_line_is_clamped_to_snapshot() -> None:
    text, start, end = source_excerpt("one\ntwo\nthree\n", {999}, 1)
    assert text == "two\nthree"
    assert (start, end) == (2, 3)


def test_external_truncation_clamps_line_end() -> None:
    external = DiscoveryExternalContext(
        "skill",
        DiscoverySourceKind.SKILL,
        "line1\nline2\nline3\nline4",
        DiscoveryProvenance("skills", "rev", "SKILL.md", "a" * 64, 10, 40),
        "reason",
    )
    snippets, used_bytes, used_tokens = assemble_context(
        [],
        {},
        {},
        (external,),
        budget=DiscoveryBudget(
            max_snippet_bytes=12,
            max_context_bytes=12,
            max_context_tokens=3,
        ),
        source_origin="source",
        source_revision="rev",
        truncation=set(),
    )
    assert used_bytes <= 12 and used_tokens <= 3
    assert snippets[0].truncated
    assert snippets[0].provenance.line_start == 10
    line_end = snippets[0].provenance.line_end
    assert line_end is not None and line_end < 40
