from __future__ import annotations

from integrations.onec_mcp.indexed_transport import _unsafe_top_level_repeat_chain


def test_rejects_long_top_level_unbounded_repeat_chain() -> None:
    assert _unsafe_top_level_repeat_chain("a*" * 20 + "b")
    assert _unsafe_top_level_repeat_chain("a+" * 20 + "b")


def test_allows_ordinary_bounded_repeat_usage() -> None:
    assert not _unsafe_top_level_repeat_chain("a*b*c*d*e*f*g*")
    assert not _unsafe_top_level_repeat_chain("(a+)+$")
