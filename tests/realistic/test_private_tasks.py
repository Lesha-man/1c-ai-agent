from __future__ import annotations

from pathlib import Path

import pytest

from tests.realistic import private_tasks as private_tasks_module
from tests.realistic.private_tasks import (
    compare_snapshot,
    derive_tasks,
    materialize_seeded_task,
    prepare_source,
    snapshot_tree,
    validate_source_root,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))


def _source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    _write(
        root / "Configuration.xml",
        """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject><Configuration><Properties><Name>PrivateFixture</Name></Properties>
</Configuration></MetaDataObject>
""",
    )
    _write(
        root / "CommonModules" / "Shared" / "Ext" / "Module.bsl",
        """Процедура ОбщаяПроверка(Значение) Экспорт
    Если Значение > 10 Тогда
        Сообщить("Порог");
    КонецЕсли;
КонецПроцедуры

Процедура Повтор(Значение) Экспорт
    Сообщить(Значение);
КонецПроцедуры
""",
    )
    _write(
        root / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl",
        """Процедура Повтор(Значение) Экспорт
    Если Значение < 0 Тогда
        Сообщить("Минус");
    КонецЕсли;
КонецПроцедуры
""",
    )
    _write(
        root / "Catalogs" / "Items" / "Forms" / "ItemForm" / "Ext" / "Form" / "Module.bsl",
        """&НаКлиенте
Процедура ПриОткрытии(Отказ)
    Сообщить("Открыто");
КонецПроцедуры
""",
    )
    _write(
        root / "Documents" / "Order" / "Ext" / "ObjectModule.bsl",
        """Процедура ПооверитьЗаказ(Сумма) Экспорт
    Если Сумма > 0 Тогда
        Сообщить("OK");
    КонецЕсли;
КонецПроцедуры
""",
    )
    _write(
        root / "Catalogs" / "Items.xml",
        """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject><Catalog><Properties><Name>Items</Name><Synonym><v8:content>Товары</v8:content></Synonym></Properties></Catalog></MetaDataObject>
""",
    )
    return root


def test_private_source_derives_five_distinct_task_families(tmp_path: Path) -> None:
    source = _source(tmp_path)

    tasks = derive_tasks(source)

    assert len(tasks) == 5
    assert {task["family"] for task in tasks} == {
        "localized-bug",
        "business-rule",
        "form",
        "metadata",
        "ambiguous-target",
    }
    assert [task["task_id"] for task in tasks] == [
        "rt-01-localized",
        "rt-02-boundary",
        "rt-04-form",
        "rt-05-metadata",
        "rt-06-ambiguous",
    ]
    assert {task["budget"]["max_attempts"] for task in tasks} == {3}
    assert {task["budget"]["max_seconds"] for task in tasks} == {840.0}
    metadata = next(task for task in tasks if task["family"] == "metadata")
    assert "<Name>" not in metadata["mutation"]["before"]
    assert "BenchmarkBroken" in metadata["mutation"]["after"]


def test_prepared_source_reuses_one_tree_walk_for_hot_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source(tmp_path)
    real_walk = private_tasks_module._walk_real_files
    walked: list[Path] = []

    def counted_walk(root: Path, label: str) -> object:
        walked.append(root)
        return real_walk(root, label)

    monkeypatch.setattr(private_tasks_module, "_walk_real_files", counted_walk)

    prepared = prepare_source(source)
    tasks = derive_tasks(prepared)
    content_paths = tuple(str(task["target_path"]) for task in tasks)
    pristine = snapshot_tree(prepared, content_paths=content_paths)
    first = tasks[0]
    destination = tmp_path / "seeded"
    seeded_value = materialize_seeded_task(prepared, first, destination)

    assert walked == [source.resolve()]
    assert seeded_value != pristine[first["target_path"]]


def test_task_derivation_streams_each_indexed_candidate_file_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source(tmp_path)
    prepared = prepare_source(source)
    assert all(hasattr(entry, "path") and hasattr(entry, "size") for entry in prepared.modules)
    assert all(hasattr(entry, "path") and hasattr(entry, "size") for entry in prepared.metadata)

    real_read = private_tasks_module._read_source_text
    reads: list[Path] = []

    def counted_read(path: Path) -> str:
        reads.append(path)
        return real_read(path)

    monkeypatch.setattr(private_tasks_module, "_read_source_text", counted_read)

    tasks = derive_tasks(prepared)

    assert len(tasks) == 5
    expected = [entry.path for entry in prepared.modules]
    # Metadata derivation stops at the first usable synonym candidate by design.
    expected.extend(entry.path for entry in prepared.metadata[:1])
    assert reads == expected


def test_each_derived_task_is_seeded_in_fresh_copy_without_mutating_source(
    tmp_path: Path,
) -> None:
    source = _source(tmp_path)
    prepared = prepare_source(source)
    tasks = derive_tasks(prepared)
    content_paths = tuple(str(task["target_path"]) for task in tasks)
    pristine = snapshot_tree(prepared, content_paths=content_paths)

    for index, task in enumerate(tasks, start=1):
        destination = tmp_path / f"task-{index}"
        seeded_value = materialize_seeded_task(prepared, task, destination)

        seeded_expected = dict(pristine)
        seeded_expected[task["target_path"]] = seeded_value
        assert compare_snapshot(seeded_expected, destination).exact

        seeded = compare_snapshot(pristine, destination)
        assert not seeded.exact
        assert seeded.changed == (task["target_path"],)
        assert not seeded.missing
        assert not seeded.unexpected
        assert compare_snapshot(pristine, source).exact


def test_path_snapshot_validates_tree_with_one_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    real_walk = private_tasks_module._walk_real_files
    calls = 0

    def counted_walk(root: Path, label: str) -> object:
        nonlocal calls
        calls += 1
        return real_walk(root, label)

    monkeypatch.setattr(private_tasks_module, "_walk_real_files", counted_walk)

    snapshot_tree(source)

    assert calls == 1


def test_source_validation_requires_hierarchical_configuration(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write(source / "Catalogs" / "Items.xml", "<Name>Items</Name>")

    try:
        validate_source_root(source)
    except ValueError as exc:
        assert "hierarchical 1C configuration dump" in str(exc)
    else:
        raise AssertionError("missing Configuration.xml must be rejected")
