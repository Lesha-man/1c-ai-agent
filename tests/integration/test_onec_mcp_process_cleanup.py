from __future__ import annotations

import asyncio
import os
import sys
from contextlib import suppress
from pathlib import Path

import pytest

from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeServer,
    NativeTool,
    SdkStdioTransport,
    TransportFailureKind,
)
from tools.onec import OperationControls

pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="MCP Job Object cleanup is Windows-specific",
)
_SAFE_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
)


class _Cancellation:
    def __init__(self) -> None:
        self.cancelled = False

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled


def _write_descendant_server(path: Path) -> None:
    path.write_text(
        """from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

app = Server("onec-mcp-descendant-cleanup-test")


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="files_search",
            description="Block after spawning one owned descendant.",
            inputSchema={"type": "object", "additionalProperties": True},
        )
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
    del arguments
    if name != "files_search":
        raise ValueError("unexpected tool")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(os.environ["MCP_CHILD_PID_PATH"]).write_text(str(child.pid), encoding="ascii")
    await anyio.sleep(60)
    return [types.TextContent(type="text", text='{"ok":true,"count":0,"hits":[]}')]


async def arun() -> None:
    async with stdio_server() as streams:
        await app.run(streams[0], streams[1], app.create_initialization_options())


if __name__ == "__main__":
    anyio.run(arun)
""",
        encoding="utf-8",
    )


def _server_spec(server: Path, pid_path: Path, cwd: Path) -> McpServerSpec:
    environment = {key: value for key, value in os.environ.items() if key.upper() in _SAFE_ENV_KEYS}
    environment["MCP_CHILD_PID_PATH"] = str(pid_path)
    return McpServerSpec(
        NativeServer.FILES,
        Path(sys.executable).resolve(),
        server.resolve(),
        cwd.resolve(),
        tuple(sorted(environment.items())),
    )


async def _pid_exists(pid: int) -> bool:
    probe = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-Command",
        (
            f"if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) "
            "{ exit 2 } else { exit 0 }"
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await probe.communicate()
    return probe.returncode == 2


async def _wait_for_descendant_pid(pid_path: Path, *, seconds: float = 10.0) -> int:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        if pid_path.is_file():
            raw_pid = pid_path.read_text(encoding="ascii").strip()
            if raw_pid.isdecimal():
                return int(raw_pid)
        await asyncio.sleep(0.05)
    raise AssertionError("MCP test server did not spawn its descendant before the deadline")


async def _start_unrelated() -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def _stop_unrelated(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=10.0)
    except TimeoutError:
        process.kill()
        await process.wait()


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_mcp_timeout_terminates_owned_descendant_but_not_unrelated_process(
    tmp_path: Path,
) -> None:
    server = tmp_path / "mcp_descendant_server.py"
    pid_path = tmp_path / "mcp-descendant.pid"
    _write_descendant_server(server)
    unrelated = await _start_unrelated()
    transport = SdkStdioTransport()
    try:
        with pytest.raises(McpTransportError) as timed_out:
            await transport.call(
                _server_spec(server, pid_path, tmp_path),
                NativeTool.FILES_SEARCH,
                {"pattern": "Catalog"},
                OperationControls(timeout_seconds=3.0),
            )

        assert timed_out.value.kind is TransportFailureKind.TIMEOUT
        assert timed_out.value.request_started
        descendant_pid = await _wait_for_descendant_pid(pid_path)
        assert not await _pid_exists(descendant_pid)
        assert unrelated.returncode is None
    finally:
        await transport.close()
        await _stop_unrelated(unrelated)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_mcp_cancellation_terminates_owned_descendant_but_not_unrelated_process(
    tmp_path: Path,
) -> None:
    server = tmp_path / "mcp_descendant_server.py"
    pid_path = tmp_path / "mcp-descendant.pid"
    _write_descendant_server(server)
    unrelated = await _start_unrelated()
    cancellation = _Cancellation()
    transport = SdkStdioTransport()
    call = asyncio.create_task(
        transport.call(
            _server_spec(server, pid_path, tmp_path),
            NativeTool.FILES_SEARCH,
            {"pattern": "Catalog"},
            OperationControls(timeout_seconds=30.0, cancellation=cancellation),
        )
    )
    try:
        descendant_pid = await _wait_for_descendant_pid(pid_path)
        cancellation.cancelled = True
        with pytest.raises(McpTransportError) as cancelled:
            await call

        assert cancelled.value.kind is TransportFailureKind.CANCELLED
        assert cancelled.value.request_started
        assert not await _pid_exists(descendant_pid)
        assert unrelated.returncode is None
    finally:
        if not call.done():
            call.cancel()
            with suppress(asyncio.CancelledError, McpTransportError):
                await call
        await transport.close()
        await _stop_unrelated(unrelated)
