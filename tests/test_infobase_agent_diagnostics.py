from __future__ import annotations

import json

import pytest

from integrations.infobase_agent_query import AgentQueryError, _extension_info, main
from integrations.infobase_extension_state import _helper_error_code


def _body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "name": "Existing",
        "active": "yes",
        "safe-mode": "yes",
        "security-profile-name": "",
        "unsafe-action-protection": "yes",
        "scope": "infobase",
    }
    body.update(overrides)
    return body


def _payload(body: object) -> str:
    return json.dumps(
        [
            {"type": "extension-info", "body": body},
            {"type": "success", "message": "ok"},
        ]
    )


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("not-json", "extension-properties-json"),
        (
            json.dumps([{"type": "error", "message": "sensitive platform detail"}]),
            "extension-properties-error-type-missing",
        ),
        (
            json.dumps(
                [
                    {
                        "type": "error",
                        "errorType": "CommandFormatError",
                        "message": "sensitive localized command detail",
                    }
                ]
            ),
            "extension-properties-command-format",
        ),
        (
            json.dumps(
                [
                    {
                        "type": "error",
                        "error_type": "FuturePlatformError",
                        "message": "sensitive localized future detail",
                    }
                ]
            ),
            "extension-properties-error-type-unknown",
        ),
        (
            json.dumps([{"type": "canceled", "message": "sensitive cancellation detail"}]),
            "extension-properties-canceled",
        ),
        (
            json.dumps([{"type": "cancel", "message": "sensitive cancellation detail"}]),
            "extension-properties-canceled",
        ),
        (
            json.dumps([{"type": "question", "message": "sensitive question detail"}]),
            "extension-properties-question",
        ),
        (
            json.dumps([{"type": "dbstru", "body": "sensitive restructure detail"}]),
            "extension-properties-dbstru",
        ),
        (
            json.dumps([{"type": "loading-issue", "message": "sensitive loading detail"}]),
            "extension-properties-loading-issue",
        ),
        (
            json.dumps([{"message": "sensitive missing type detail"}]),
            "extension-properties-type-missing",
        ),
        (
            json.dumps([{"type": "future-type", "message": "sensitive future type detail"}]),
            "extension-properties-type-unknown",
        ),
        (
            json.dumps([{"type": "log", "message": "informational-only"}]),
            "extension-properties-no-success",
        ),
        (_payload(["unsupported"]), "extension-properties-body"),
        (_payload(_body(name="")), "extension-properties-name"),
        (_payload(_body(active=None)), "extension-properties-active"),
        (_payload(_body(**{"safe-mode": None})), "extension-properties-safe-mode"),
        (
            _payload(_body(**{"security-profile-name": 7})),
            "extension-properties-security-profile",
        ),
        (
            _payload(_body(**{"unsafe-action-protection": None})),
            "extension-properties-unsafe-action",
        ),
        (_payload(_body(scope="")), "extension-properties-scope"),
    ],
)
def test_extension_properties_failures_have_bounded_safe_subcodes(raw: str, code: str) -> None:
    with pytest.raises(AgentQueryError) as captured:
        _extension_info(raw)

    assert captured.value.code == code
    assert "sensitive" not in str(captured.value)


def test_extension_properties_accept_terminal_extension_info_without_success() -> None:
    result = _extension_info(json.dumps([{"type": "extension-info", "body": _body()}]))
    extensions = result["extensions"]

    assert isinstance(extensions, list)
    assert [item["name"] for item in extensions] == ["Existing"]


def test_extension_properties_accept_empty_array_as_authoritative_zero_set() -> None:
    assert _extension_info("[]") == {"schema_version": 1, "extensions": []}


@pytest.mark.parametrize(
    "code",
    [
        "extension-properties-json",
        "extension-properties-operation",
        "extension-properties-canceled",
        "extension-properties-command-format",
        "extension-properties-error-type-missing",
        "extension-properties-error-type-unknown",
        "extension-properties-not-connected",
        "extension-properties-not-found",
        "extension-properties-infobase-not-found",
        "extension-properties-access-required",
        "extension-properties-unknown-error",
        "extension-properties-question",
        "extension-properties-dbstru",
        "extension-properties-loading-issue",
        "extension-properties-type-missing",
        "extension-properties-type-unknown",
        "extension-properties-no-success",
        "extension-properties-body",
        "extension-properties-name",
        "extension-properties-active",
        "extension-properties-safe-mode",
        "extension-properties-security-profile",
        "extension-properties-unsafe-action",
        "extension-properties-scope",
    ],
)
def test_extension_property_subcodes_are_allowlisted_for_product_error(code: str) -> None:
    stderr = f"untrusted detail\nagent-query-error:{code}\n"

    assert _helper_error_code(stderr) == code


def test_unknown_helper_subcode_is_not_reflected_to_product_error() -> None:
    assert _helper_error_code("agent-query-error:secret-path-C:/customer/base\n") == "unclassified"


def test_main_emits_only_bounded_extension_property_subcode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fail_query(*args: object) -> dict[str, object]:
        del args
        raise AgentQueryError(
            "customer path and localized platform output",
            code="extension-properties-scope",
        )

    monkeypatch.setattr("integrations.infobase_agent_query.query", _fail_query)

    assert main(["helper", "onec", "run-root", "secret"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "agent-query-error:extension-properties-scope\n"
    assert "customer path" not in captured.err
    assert "localized" not in captured.err
