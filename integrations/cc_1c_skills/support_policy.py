from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from integrations.onec_cli.process import (
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)
from tools.onec import OperationControls

_PROJECT_FILE = ".v8-project.json"


class SupportedMetadataPolicyRunner:
    """Expose an explicit upstream support warning policy for authorized direct edits.

    The pinned meta-edit script remains unchanged. When repository change policy has
    already selected base-configuration mutation, this runner gives the script an
    ephemeral `.v8-project.json` whose `editingAllowedCheck=warn` keeps the upstream
    support warning visible while allowing the structural edit to proceed. The policy
    file lives outside the source tree and is removed after the owned process exits.
    """

    def __init__(
        self,
        inner: ProcessRunner,
        source_root: Path,
        *,
        allow_supported_direct_edit: Callable[[], bool],
    ) -> None:
        self._inner = inner
        try:
            self._source_root = Path(os.path.abspath(os.fspath(source_root))).resolve(strict=True)
        except OSError as exc:
            raise ValueError("metadata support policy source_root must be resolvable") from exc
        if not self._source_root.is_dir():
            raise ValueError("metadata support policy source_root must be an existing directory")
        self._allow_supported_direct_edit = allow_supported_direct_edit

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        if not self._direct_edit_allowed():
            return await self._inner.run(request, controls)

        policy_root: Path | None = None
        try:
            policy_root = Path(tempfile.mkdtemp(prefix="onec-meta-support-policy-"))
            payload = {
                "databases": [
                    {
                        "configSrc": str(self._source_root),
                        "editingAllowedCheck": "warn",
                    }
                ]
            }
            (policy_root / _PROJECT_FILE).write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError as exc:
            if policy_root is not None:
                shutil.rmtree(policy_root, ignore_errors=True)
            raise ProcessStartupError("cannot materialize metadata support policy") from exc

        try:
            return await self._inner.run(replace(request, cwd=policy_root), controls)
        finally:
            shutil.rmtree(policy_root, ignore_errors=True)

    def _direct_edit_allowed(self) -> bool:
        try:
            return self._allow_supported_direct_edit() is True
        except Exception:  # noqa: BLE001 - policy callback failures must fail closed.
            return False


__all__ = ["SupportedMetadataPolicyRunner"]
