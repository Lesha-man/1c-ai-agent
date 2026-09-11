from __future__ import annotations

from dataclasses import replace

from .infobase_intake import PreparedInfobaseCapture
from .local_runtime_config import LocalRuntimeConfig


def local_runtime_config_from_capture(
    template: LocalRuntimeConfig,
    capture: PreparedInfobaseCapture,
) -> LocalRuntimeConfig:
    """Bind one verified selected-infobase capture to the existing runtime contract.

    The captured base source is already run-owned, so it becomes the mutable workspace.
    Captured customer extensions remain separate immutable inputs and are snapshotted again
    by LocalRuntime before disposable TEST construction. No selected-base connection or
    credentials enter the runtime configuration.
    """

    updated = template.with_overrides(
        workspace_root=capture.base_source_root,
        preexisting_extensions=capture.extensions,
    )
    return replace(
        updated,
        source_origin=capture.source_origin,
        source_revision=capture.source_revision,
    )


__all__ = ["local_runtime_config_from_capture"]
