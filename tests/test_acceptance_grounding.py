from agent._planner_parse import _grounded_in


def test_acceptance_grounding_does_not_match_numeric_substrings() -> None:
    material = ("the field итог must equal 42",)

    assert _grounded_in("42", material)
    assert not _grounded_in("2", material)
    assert not _grounded_in("4", material)
