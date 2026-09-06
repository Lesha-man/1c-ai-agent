from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from integrations.onec_mcp.adapter import _transport_failure
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeServer,
    SdkStdioTransport,
    TransportFailureKind,
    _OwnerCommand,
    _SessionOwner,
    _run_controlled,
)
from tools.onec import (
    CapabilityName,
    FailureKind,
    OperationControls,
    OperationScope,
    Retryability,
)


def _owner(tmp_path: Path) -> _SessionOwner:
    queue: asyncio.Queue[_OwnerCommand | None] = asyncio.Queue()
    return _SessionOwner(
        server=McpServerSpec(
            NativeServer.FILES,
            tmp_path / "python",
            tmp_path / "server.py",
            tmp_path,
            (),
        ),
        queue=queue,
        ready=asyncio.Event(),
        stopped=asyncio.Event(),
    )


@pytest.mark.asyncio
async def test_failed_sdk_termination_retains_exact_registered_owner_for_reconciliation(
    tmp_path: Path,
) -> None:
    transport = SdkStdioTransport()
    owner = _owner(tmp_path)
    process = object()

    async def denied(candidate: object) -> None:
        assert candidate is process
        raise OSError("termination denied")

    owner.sdk_process = process
    owner.sdk_terminator = denied
    transport._owners[NativeServer.FILES] = owner

    with pytest.raises(McpTransportError) as failed:
        await transport._reset_owner(
            NativeServer.FILES,
            owner,
            request_started=True,
        )

    assert failed.value.kind is TransportFailureKind.TERMINATION_UNCONFIRMED
    assert failed.value.request_started
    assert transport._owners[NativeServer.FILES] is owner
    assert owner.sdk_process is process
    assert owner.sdk_terminator is denied


@pytest.mark.asyncio
async def test_successful_sdk_termination_releases_exact_owner(
    tmp_path: Path,
) -> None:
    transport = SdkStdioTransport()
    owner = _owner(tmp_path)
    process = object()

    async def terminate(candidate: object) -> None:
        assert candidate is process

    owner.sdk_process = process
    owner.sdk_terminator = terminate

    await transport._terminate_owned_process_tree(owner)

    assert owner.sdk_process is None
    assert owner.sdk_terminator is None


@pytest.mark.asyncio
async def test_timeout_surfaces_unconfirmed_cleanup_instead_of_claiming_timeout() -> None:
    started = [False]

    async def operation() -> None:
        started[0] = True
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError as exc:
            raise McpTransportError(
                TransportFailureKind.TERMINATION_UNCONFIRMED,
                "owned cleanup could not be confirmed",
                request_started=True,
            ) from exc

    with pytest.raises(McpTransportError) as failed:
        await _run_controlled(
            operation(),
            OperationControls(timeout_seconds=0.01),
            started,
        )

    assert failed.value.kind is TransportFailureKind.TERMINATION_UNCONFIRMED
    assert failed.value.request_started


def test_unconfirmed_read_only_cleanup_requires_reconciliation_before_retry() -> None:
    result = _transport_failure(
        CapabilityName.SEARCH_CODE,
        OperationScope.full(),
        McpTransportError(
            TransportFailureKind.TERMINATION_UNCONFIRMED,
            "owned cleanup could not be confirmed",
        ),
    )

    assert result.failure is not None
    assert result.failure.kind is FailureKind.INTERNAL
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
