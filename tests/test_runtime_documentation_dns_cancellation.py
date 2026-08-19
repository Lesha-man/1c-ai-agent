from __future__ import annotations

import asyncio
from time import monotonic

import pytest

import integrations.onec_docs.http as http_module
from integrations.onec_docs.http import SubprocessDocumentationResolver


class _BlockingDnsProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.communicating = asyncio.Event()
        self.killed = False
        self.waited = False

    async def communicate(self) -> tuple[bytes, bytes]:
        self.communicating.set()
        await asyncio.Event().wait()
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        self.waited = True
        if self.returncode is None:
            self.returncode = -9
        return self.returncode


@pytest.mark.asyncio
async def test_dns_resolver_cancellation_terminates_owned_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _BlockingDnsProcess()

    async def fake_spawn(*args: object, **kwargs: object) -> _BlockingDnsProcess:
        del args, kwargs
        return process

    module_state = vars(http_module)
    monkeypatch.setattr(module_state["asyncio"], "create_subprocess_exec", fake_spawn)
    task = asyncio.create_task(
        SubprocessDocumentationResolver().resolve(
            "1c-dn.com",
            443,
            monotonic() + 30.0,
        )
    )
    await process.communicating.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.killed
    assert process.waited
