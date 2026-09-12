from __future__ import annotations

import json

import pytest

from integrations.infobase_agent_query import (
    AgentQueryError,
    _extension_hint,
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


def _extension_response() -> str:
    return json.dumps(
        [
            {
                "type": "extension-info",
                "body": {
                    "name": "Existing",
                    "active": "yes",
                    "safe-mode": "yes",
                    "security-profile-name": "",
                    "unsafe-action-protection": "yes",
                    "scope": "infobase",
                },
            }
        ]
    )


def test_extension_properties_retries_command_format_with_safe_known_extension() -> None:
    primary = "config extensions properties get --all-extensions"
    fallback = "config extensions properties get --extension Existing --all-extensions"
    command_error = json.dumps(
        [
            {
                "type": "error",
                "error-type": "CommandFormatError",
                "message": "localized detail must not escape",
            }
        ]
    )
    channel = _ShellChannel(
        [
            f"{primary}\r\n{command_error}\r\n".encode(),
            b"designer> ",
            f"{fallback}\r\n{_extension_response()}\r\n".encode(),
            b"designer> ",
        ]
    )

    result = _extension_properties(channel, "Existing")

    assert result["schema_version"] == 1
    assert channel.sent == [f"{primary}\n".encode(), f"{fallback}\n".encode()]


def test_extension_properties_does_not_retry_non_format_error() -> None:
    primary = "config extensions properties get --all-extensions"
    operation_error = json.dumps(
        [
            {
                "type": "error",
                "error-type": "DesignerNotConnectedToInfoBase",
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
        _extension_properties(channel, "Existing")

    assert captured.value.code == "extension-properties-not-connected"
    assert "localized detail" not in str(captured.value)
    assert channel.sent == [f"{primary}\n".encode()]


def test_extension_hint_rejects_shell_unsafe_value() -> None:
    with pytest.raises(AgentQueryError, match="extension hint is invalid"):
        _extension_hint("Existing --all-extensions")
