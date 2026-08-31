from __future__ import annotations

from types import SimpleNamespace

from scripts.run_realistic_luna_canary import (
    CANARY_ATTRIBUTE,
    CANARY_MAX_MODEL_TURNS,
    CANARY_MODEL,
    CANARY_REASONING_EFFORT,
    CANARY_STRING_LENGTH,
    CANARY_TASK_SECONDS,
    _goal,
    _select_catalog,
)


def test_luna_canary_is_one_small_real_metadata_task(tmp_path) -> None:
    skipped = tmp_path / "Catalogs" / "Already.xml"
    target = tmp_path / "Catalogs" / "Target.xml"
    skipped.parent.mkdir()
    skipped.write_text(f"<Name>{CANARY_ATTRIBUTE}</Name>", encoding="utf-8")
    target.write_text("<Catalog><Name>Target</Name></Catalog>", encoding="utf-8")
    source = SimpleNamespace(
        metadata=(
            SimpleNamespace(relative="Catalogs/Already.xml", path=skipped),
            SimpleNamespace(relative="Catalogs/Target.xml", path=target),
        )
    )

    name, path = _select_catalog(source)
    goal = _goal(name)

    assert CANARY_MODEL == "gpt-5.6-luna"
    assert CANARY_REASONING_EFFORT == "low"
    assert CANARY_MAX_MODEL_TURNS == 4
    assert CANARY_TASK_SECONDS == 240.0
    assert CANARY_STRING_LENGTH == 20
    assert (name, path) == ("Target", "Catalogs/Target.xml")
    assert "справочник `Target`" in goal
    assert f"`{CANARY_ATTRIBUTE}`" in goal
    assert "Строка(20)" in goal
    assert "Других изменений не вносите" in goal
