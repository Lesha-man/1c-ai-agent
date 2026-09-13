from __future__ import annotations

import json
from pathlib import Path

from integrations.infobase_extension_state import _secret_payload
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)


def test_agent_secret_payload_carries_complete_dumped_extension_set(tmp_path: Path) -> None:
    selected_root = tmp_path / "selected"
    selected_root.mkdir()
    (selected_root / "1Cv8.1CD").write_bytes(b"fixture")
    selected = SelectedInfobase(
        "Developer TEST",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.FILE,
        file_path=selected_root,
    )

    payload = json.loads(
        _secret_payload(
            selected,
            InfobaseCredentials("capture-user", "super-secret"),
            ("Existing", "Second"),
        )
    )

    assert payload["extensions"] == ["Existing", "Second"]
    assert payload["username"] == "capture-user"
    assert payload["password"] == "super-secret"
