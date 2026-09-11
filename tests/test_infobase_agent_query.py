from __future__ import annotations

import json

import pytest

from integrations.infobase_agent_query import AgentQueryError, _extension_info, _require_success


def _payload(body: dict[str, object]) -> str:
    return json.dumps(
        [
            {"type": "extension-info", "body": body},
            {"type": "success", "message": "ok"},
        ]
    )


def test_extension_info_normalizes_agent_json_shape() -> None:
    result = _extension_info(
        _payload(
            {
                "name": "Existing",
                "active": "yes",
                "safe-mode": "yes",
                "security-profile-name": "",
                "unsafe-action-protection": "yes",
                "scope": "infobase",
            }
        )
    )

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
            }
        ],
    }


def test_extension_info_accepts_camel_case_agent_keys() -> None:
    result = _extension_info(
        _payload(
            {
                "Name": "Existing",
                "Active": True,
                "SafeMode": True,
                "SecurityProfileName": "",
                "UnsafeActionProtection": True,
                "Scope": "infobase",
            }
        )
    )

    extension = result["extensions"]
    assert isinstance(extension, list)
    assert extension[0]["name"] == "Existing"


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        json.dumps([{"type": "error", "message": "boom"}]),
        json.dumps([{"type": "extension-info", "body": {}}]),
    ],
)
def test_agent_success_contract_fails_closed(raw: str) -> None:
    with pytest.raises(AgentQueryError):
        _require_success(raw)


def test_extension_info_requires_authoritative_fields() -> None:
    with pytest.raises(AgentQueryError, match="safe-mode"):
        _extension_info(
            _payload(
                {
                    "name": "Existing",
                    "active": "yes",
                    "scope": "infobase",
                }
            )
        )
