from __future__ import annotations

import json

import pytest

from integrations.infobase_agent_query import (
    AgentQueryError,
    _extension_hints,
    _extension_properties,
)


class _ShellChannel:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.sent: list[bytes] = []

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)

    def recv(self, size: int) -> bytes:
        del size
        return self.chunks.pop(0)


def _extension_response(name: str) -> str:
    return json.dumps(
        [
            {
                "type": "extension-info",
                "body": {
                    "name": name,
                    "active": "yes",
                    "safe-mode": "yes",
                    "security-profile-name": "",
                    "unsafe-action-protection": "yes",
                    "scope": "infobase",
                },
            }
        ]
    )


def test_extension_properties_falls_back_to_each_safe_known_extension() -> None:
    primary = "config extensions properties get --all-extensions"
    first = "config extensions properties get --extension Existing"
    second = "config extensions properties get --extension Second"
    command_error = json.dumps(
        [
            {
                "type": "error",
                "errorType": "CommandFormatError",
                "message": "localized detail must not escape",
            }
        ]
    )
    channel = _ShellChannel(
        [
            f"{primary}\r\n{command_error}\r\n".encode(),
            b"designer> ",
            f"{first}\r\n{_extension_response('Existing')}\r\n".encode(),
            b"designer> ",
            f"{second}\r\n{_extension_response('Second')}\r\n".encode(),
            b"designer> ",
        ]
    )

    result = _extension_properties(channel, ("Existing", "Second"))

    assert result == {
        "schema_version": 1,
        "extensions": [
            {
                "name": "Existing",
                "active": True,
                "safe_mode_kind": "boolean",
                "safe_mode": True,
                "safe_mode_profile": None,
                "unsafe_action_protection": True,
                "scope": "infobase",
            },
            {
                "name": "Second",
                "active": True,
                "safe_mode_kind": "boolean",
                "safe_mode": True,
                "safe_mode_profile": None,
                "unsafe_action_protection": True,
                "scope": "infobase",
            },
        ],
    }
    assert channel.sent == [
        f"{primary}\n".encode(),
        f"{first}\n".encode(),
        f"{second}\n".encode(),
    ]


def test_extension_properties_falls_back_when_error_type_is_missing() -> None:
    primary = "config extensions properties get --all-extensions"
    fallback = "config extensions properties get --extension Existing"
    operation_error = json.dumps([{"type": "error", "message": "localized detail must not escape"}])
    channel = _ShellChannel(
        [
            f"{primary}\r\n{operation_error}\r\n".encode(),
            b"designer> ",
            f"{fallback}\r\n{_extension_response('Existing')}\r\n".encode(),
            b"designer> ",
        ]
    )

    result = _extension_properties(channel, ("Existing",))
    extensions = result["extensions"]

    assert isinstance(extensions, list)
    assert [item["name"] for item in extensions] == ["Existing"]
    assert channel.sent == [f"{primary}\n".encode(), f"{fallback}\n".encode()]


def test_extension_properties_falls_back_on_unexpected_all_query_response() -> None:
    primary = "config extensions properties get --all-extensions"
    fallback = "config extensions properties get --extension Existing"
    unexpected = json.dumps([{"type": "question", "message": "localized detail must not escape"}])
    channel = _ShellChannel(
        [
            f"{primary}\r\n{unexpected}\r\n".encode(),
            b"designer> ",
            f"{fallback}\r\n{_extension_response('Existing')}\r\n".encode(),
            b"designer> ",
        ]
    )

    result = _extension_properties(channel, ("Existing",))
    extensions = result["extensions"]

    assert isinstance(extensions, list)
    assert [item["name"] for item in extensions] == ["Existing"]
    assert channel.sent == [f"{primary}\n".encode(), f"{fallback}\n".encode()]


def test_extension_properties_does_not_retry_known_non_format_error() -> None:
    primary = "config extensions properties get --all-extensions"
    operation_error = json.dumps(
        [
            {
                "type": "error",
                "error_type": "DesignerNotConnectedToInfoBase",
                "message": "localized detail must not escape",
            }
        ]
    )
    channel = _ShellChannel(
        [
            f"{primary}\r\n{operation_error}\r\n".encode(),
            b"designer> ",
        ]
    )

    with pytest.raises(AgentQueryError) as captured:
        _extension_properties(channel, ("Existing",))

    assert captured.value.code == "extension-properties-not-connected"
    assert "localized detail" not in str(captured.value)
    assert channel.sent == [f"{primary}\n".encode()]


def test_extension_properties_does_not_fallback_for_authoritative_zero_set() -> None:
    primary = "config extensions properties get --all-extensions"
    channel = _ShellChannel(
        [
            f"{primary}\r\n[]\r\n".encode(),
            b"designer> ",
        ]
    )

    assert _extension_properties(channel, ()) == {"schema_version": 1, "extensions": []}
    assert channel.sent == [f"{primary}\n".encode()]


def test_extension_hints_reject_shell_unsafe_or_duplicate_values() -> None:
    with pytest.raises(AgentQueryError, match="extension hint is invalid"):
        _extension_hints({"extensions": ["Existing --all-extensions"]})
    with pytest.raises(AgentQueryError, match="contains duplicates"):
        _extension_hints({"extensions": ["Existing", "existing"]})
