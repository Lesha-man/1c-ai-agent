from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

from . import _onec_contract as _impl
from ._onec_contract import *  # noqa: F403

# Keep the public contract owned by tools.onec even though the exact prior implementation
# is retained in a private module so review follow-ups can stay small and auditable.
for _name, _value in tuple(globals().items()):
    if not _name.startswith("_") and getattr(_value, "__module__", None) == _impl.__name__:
        _value.__module__ = __name__

MAX_TEST_SUMMARY_CHARS = 2048
_DATABASE_UPDATE_SUCCESS_EVIDENCE_KINDS = frozenset({_impl.EvidenceKind.NATIVE_RESULT})

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class TestObservation(_impl.TestObservation):
    """Acceptance-test observation bounded for durable agent context."""

    def __post_init__(self) -> None:
        if len(self.summary) > MAX_TEST_SUMMARY_CHARS:
            raise ValueError("test observation summary exceeds the contract bound")


class OperationResult(_impl.OperationResult[T], Generic[T]):
    """Operation result with authoritative evidence for database updates."""

    def __post_init__(self) -> None:
        super().__post_init__()
        if (
            self.status is _impl.OperationStatus.SUCCEEDED
            and self.operation is _impl.CapabilityName.UPDATE_DATABASE
            and not any(
                item.kind in _DATABASE_UPDATE_SUCCESS_EVIDENCE_KINDS for item in self.evidence
            )
        ):
            raise ValueError(
                "successful update_database requires authoritative native-result evidence"
            )


def __getattr__(name: str) -> object:
    return getattr(_impl, name)
