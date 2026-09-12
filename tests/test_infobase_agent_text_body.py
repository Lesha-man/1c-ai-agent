from __future__ import annotations

import json

import pytest

from integrations.infobase_agent_query import AgentQueryError, _extension_info


def _payload(body: object) -> str:
    return json.dumps(
        [
            {"type": "extension-info", "body": body},
            {"type": "success", "message": ""},
        ]
    )


def test_extension_info_accepts_colon_delimited_text_body() -> None:
    result = _extension_info(
        _payload(
            """
name                         : Existing
active                       : yes
purpose                      : add-on
safe-mode                    : yes
security-profile-name        :
unsafe-action-protection     : yes
used-in-distributed-infobase : no
scope                        : infobase
hash-sum                     : "ignored"
""".strip()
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


@pytest.mark.parametrize(
    "body",
    [
        "name Existing",
        "name: Existing\nname: Duplicate",
        "\n\n",
    ],
)
def test_extension_info_rejects_malformed_text_body(body: str) -> None:
    with pytest.raises(AgentQueryError) as captured:
        _extension_info(_payload(body))

    assert captured.value.code == "extension-properties-body"
