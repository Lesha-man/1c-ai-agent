from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from tests.realistic.pack import (
    RealisticPackError,
    compare_snapshot,
    load_tasks,
    materialize_seeded_task,
    snapshot_tree,
    validate_pack,
    validate_source_checkout,
)


def _source_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "upstream"
    source = checkout / "src"
    source.mkdir(parents=True)
    (checkout / "LICENSE").write_text(
        "MIT License\n\nPermission is hereby granted, free of charge, to any person obtaining a copy\n",
        encoding="utf-8",
    )
    contents: dict[str, list[str]] = {}
    for task in load_tasks():
        target = cast(str, task["target_path"])
        mutation = cast(dict[str, object], task["mutation"])
        contents.setdefault(target, []).append(cast(str, mutation["before"]))
    for relative, needles in contents.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(needles) + "\n"
        if relative == "Configuration.xml":
            body = "<Configuration><Name>Gitter</Name>\n" + body + "</Configuration>\n"
        path.write_text(body, encoding="utf-8")
    return checkout


def test_realistic_pack_declares_six_required_task_families() -> None:
    report = validate_pack()
    families = cast(tuple[str, ...], report["families"])
    assert report["task_count"] == 6
    assert report["source_revision"] == "ed18d14397db05526453acdbfcdc661359c4eb97"
    assert report["source_tree"] == "d779930a7f302ca7e70580e0b35228c1b8125647"
    assert set(families) == {
        "localized-bug",
        "business-rule",
        "shared-common-module",
        "form",
        "metadata",
        "ambiguous-target",
    }


def test_source_checkout_requires_standalone_pinned_shape(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    source = validate_source_checkout(checkout)
    assert source == (checkout / "src").resolve()


def test_source_checkout_rejects_configuration_extension(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    config = checkout / "src" / "Configuration.xml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "<Configuration>",
            "<Configuration><ConfigurationExtensionPurpose>Customization"
            "</ConfigurationExtensionPurpose>",
        ),
        encoding="utf-8",
    )
    with pytest.raises(RealisticPackError, match="standalone configuration"):
        validate_source_checkout(checkout)


def test_seeded_task_is_a_single_known_delta_from_upstream(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    source = validate_source_checkout(checkout)
    pristine = snapshot_tree(source)
    task = load_tasks()[0]
    workspace = tmp_path / "workspace"
    materialize_seeded_task(source, task, workspace)
    seeded = compare_snapshot(pristine, workspace)
    assert seeded.changed == (task["target_path"],)
    assert not seeded.missing
    assert not seeded.unexpected
    target = cast(str, task["target_path"])
    (workspace / target).write_bytes((source / target).read_bytes())
    assert compare_snapshot(pristine, workspace).exact


def test_source_checkout_rejects_ambiguous_seed_match(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    task = load_tasks()[0]
    target = checkout / "src" / cast(str, task["target_path"])
    mutation = cast(dict[str, object], task["mutation"])
    before = cast(str, mutation["before"])
    target.write_text(target.read_text(encoding="utf-8") + before + "\n", encoding="utf-8")
    with pytest.raises(RealisticPackError, match="exactly once"):
        validate_source_checkout(checkout)
