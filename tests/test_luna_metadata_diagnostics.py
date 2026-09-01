from __future__ import annotations

from types import SimpleNamespace

from tests.golden import _safe_diagnostic_enum_value


def test_luna_metadata_diagnostic_enum_values_are_allowlisted() -> None:
    secret = "SENSITIVE-NATIVE-DIAGNOSTIC"

    assert _safe_diagnostic_enum_value(None) == "none"
    assert _safe_diagnostic_enum_value(SimpleNamespace(value=secret)) == "other"
    assert secret not in _safe_diagnostic_enum_value(SimpleNamespace(value=secret))

    for value in (
        "failed",
        "timeout",
        "mutated",
        "after_reconciliation",
        "blocked",
        "write_text",
        "dump_objects",
        "load_changes",
    ):
        assert _safe_diagnostic_enum_value(SimpleNamespace(value=value)) == value
