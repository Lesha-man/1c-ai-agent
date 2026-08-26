from __future__ import annotations

import hashlib

import pytest

from agent._source_patch import (
    SourcePatch,
    SourcePatchError,
    SourcePatchOperation,
    materialize_source_patch,
    parse_source_patch,
)
from tools.onec import SourcePath

PATH = SourcePath("CommonModules/PatchTarget/Ext/Module.bsl")


def _patch(
    source: str,
    *operations: SourcePatchOperation,
    path: SourcePath = PATH,
    digest: str | None = None,
) -> SourcePatch:
    expected = hashlib.sha256(source.encode("utf-8")).hexdigest() if digest is None else digest
    return SourcePatch(path, expected, tuple(operations))


def _apply(source: str, *operations: SourcePatchOperation) -> str:
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return materialize_source_patch(
        _patch(source, *operations),
        current_sha256=digest,
        current_content=source,
    ).content


def test_source_patch_replaces_one_line_and_preserves_surrounding_crlf_unicode() -> None:
    source = 'Процедура Расчет()\r\n    Сумма = 1;\r\n    Сообщить("готово");\r\nКонецПроцедуры\r\n'

    candidate = _apply(
        source,
        SourcePatchOperation("    Сумма = 1;", "    Сумма = 2;"),
    )

    assert candidate == source.replace("    Сумма = 1;", "    Сумма = 2;")
    assert candidate.startswith("Процедура Расчет()\r\n")
    assert candidate.endswith('    Сообщить("готово");\r\nКонецПроцедуры\r\n')


def test_source_patch_supports_insertion_by_replacing_unique_anchor_with_itself() -> None:
    source = "Процедура Расчет()\n    Возврат;\nКонецПроцедуры\n"
    anchor = "Процедура Расчет()\n"

    candidate = _apply(
        source,
        SourcePatchOperation(anchor, anchor + "    Результат = 1;\n"),
    )

    assert candidate == "Процедура Расчет()\n    Результат = 1;\n    Возврат;\nКонецПроцедуры\n"


def test_source_patch_supports_deletion() -> None:
    source = "Процедура Расчет()\n    Лишнее = 1;\n    Возврат;\nКонецПроцедуры\n"

    candidate = _apply(
        source,
        SourcePatchOperation("    Лишнее = 1;\n", ""),
    )

    assert candidate == "Процедура Расчет()\n    Возврат;\nКонецПроцедуры\n"


def test_source_patch_initializes_empty_source_with_single_empty_anchor() -> None:
    replacement = "Процедура Новая()\nКонецПроцедуры\n"

    candidate = _apply("", SourcePatchOperation("", replacement))

    assert candidate == replacement


def test_source_patch_rejects_empty_anchor_on_non_empty_source() -> None:
    with pytest.raises(SourcePatchError, match="only for one operation on an empty source"):
        _apply("Value = 1;\n", SourcePatchOperation("", "Value = 2;\n"))


def test_source_patch_rejects_empty_anchor_combined_with_other_operations() -> None:
    with pytest.raises(SourcePatchError, match="only for one operation on an empty source"):
        _apply(
            "",
            SourcePatchOperation("", "Value = 1;\n"),
            SourcePatchOperation("Missing", "Replacement"),
        )


def test_source_patch_applies_multiple_non_overlapping_operations_against_original_snapshot() -> (
    None
):
    source = "A = 1;\nMiddle = 2;\nZ = 3;\n"

    candidate = _apply(
        source,
        SourcePatchOperation("A = 1;", "A = 10;"),
        SourcePatchOperation("Z = 3;", "Z = 30;"),
    )

    assert candidate == "A = 10;\nMiddle = 2;\nZ = 30;\n"


def test_source_patch_rejects_stale_revision_and_cannot_replay_after_intervening_change() -> None:
    revision_a = "Value = 1;\n"
    revision_b = "Value = 2;\n"
    patch = _patch(revision_a, SourcePatchOperation("Value = 1;", "Value = 3;"))
    digest_b = hashlib.sha256(revision_b.encode("utf-8")).hexdigest()

    with pytest.raises(SourcePatchError, match="stale or fabricated"):
        materialize_source_patch(
            patch,
            current_sha256=digest_b,
            current_content=revision_b,
        )


def test_source_patch_rejects_missing_and_ambiguous_anchor() -> None:
    source = "Value = 1;\nValue = 1;\n"
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()

    with pytest.raises(SourcePatchError, match="missing"):
        materialize_source_patch(
            _patch(source, SourcePatchOperation("Missing = 1;", "Missing = 2;")),
            current_sha256=digest,
            current_content=source,
        )
    with pytest.raises(SourcePatchError, match="ambiguous"):
        materialize_source_patch(
            _patch(source, SourcePatchOperation("Value = 1;", "Value = 2;")),
            current_sha256=digest,
            current_content=source,
        )


def test_source_patch_rejects_overlapping_operations() -> None:
    source = "Alpha Beta Gamma\n"

    with pytest.raises(SourcePatchError, match="overlap"):
        _apply(
            source,
            SourcePatchOperation("Alpha Beta", "A"),
            SourcePatchOperation("Beta Gamma", "B"),
        )


def test_source_patch_rejects_duplicate_and_noop_operations() -> None:
    operation = SourcePatchOperation("Value = 1;", "Value = 2;")
    source = "Value = 1;\n"

    with pytest.raises(SourcePatchError, match="duplicate"):
        _patch(source, operation, operation)
    with pytest.raises(SourcePatchError, match="no-op"):
        SourcePatchOperation("Value = 1;", "Value = 1;")


def test_source_patch_rejects_malformed_shape_and_non_utf8_text() -> None:
    with pytest.raises(SourcePatchError, match="unexpected or missing"):
        parse_source_patch(
            {
                "path": PATH.value,
                "expected_sha256": "0" * 64,
                "operations": [],
                "content": "legacy full file",
            }
        )
    with pytest.raises(SourcePatchError, match="UTF-8"):
        SourcePatchOperation("Value = 1;", "\ud800")


def test_source_patch_rejects_internal_snapshot_hash_mismatch() -> None:
    source = "Value = 1;\n"
    patch = _patch(source, SourcePatchOperation("Value = 1;", "Value = 2;"))

    with pytest.raises(SourcePatchError, match="snapshot hash"):
        materialize_source_patch(
            patch,
            current_sha256="0" * 64,
            current_content=source,
        )
