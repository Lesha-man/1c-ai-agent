from agent._planner_parse import _grounded_in, _source_path_overlaps_targets
from tools.onec import SourcePath


def test_acceptance_grounding_does_not_match_numeric_substrings() -> None:
    material = ("the field итог must equal 42",)

    assert _grounded_in("42", material)
    assert not _grounded_in("2", material)
    assert not _grounded_in("4", material)


def test_acceptance_expected_oracle_excludes_source_from_mutating_metadata_tree() -> None:
    mutating_targets = frozenset(
        {"Catalog.GoldenItem.Form.ItemForm.InputField.GoldenCode.Attribute.Code"}
    )

    assert _source_path_overlaps_targets(
        SourcePath("Catalogs/GoldenItem/Forms/ItemForm.xml"),
        mutating_targets,
    )
    assert not _source_path_overlaps_targets(
        SourcePath("docs/fixture-expectation.md"),
        mutating_targets,
    )
