from __future__ import annotations

from enum import StrEnum


class ModelStage(StrEnum):
    """Repository-owned model stages used by runtime composition and telemetry."""

    PLANNING = "planning"
    AUTHORING = "authoring"
    REPAIR = "repair"
    FINAL_REVIEW = "final_review"


MODEL_STAGES = tuple(ModelStage)


__all__ = ["MODEL_STAGES", "ModelStage"]
