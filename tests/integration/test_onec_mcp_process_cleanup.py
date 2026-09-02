from __future__ import annotations

import asyncio
import os
import subprocess
import sys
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

pytestmark = pytest.mark.skipif(os.name != "nt", reason="MCP Job Object cleanup is Windows-specific")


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


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_mcp_timeout_terminates_owned_descendant_but_not_unrelated_process(
    tmp_path: Path,
) -> None:
    server = tmp_path / "mcp_descendant_server.py"
    pid_path = tmp_path / "mcp-descendant.pid"
    _write_descendant_server(server)
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    transport = SdkStdioTransport()
    spec = McpServerSpec(
        NativeServer.FILES,
        Path(sys.executable).resolve(),
        server.resolve(),
        tmp_path.resolve(),
        (("MCP_CHILD_PID_PATH", str(pid_path)),),
    )
    try:
        with pytest.raises(McpTransportError) as timed_out:
            await transport.call(
                spec,
                NativeTool.FILES_SEARCH,
                {"pattern": "Catalog"},
                OperationControls(timeout_seconds=3.0),
            )

        assert timed_out.value.kind is TransportFailureKind.TIMEOUT
        assert timed_out.value.request_started
        assert pid_path.is_file()
        descendant_pid = int(pid_path.read_text(encoding="ascii"))
        assert not await _pid_exists(descendant_pid)
        assert unrelated.poll() is None
    finally:
        await transport.close()
        if unrelated.poll() is None:
            unrelated.terminate()
        unrelated.wait(timeout=10)
