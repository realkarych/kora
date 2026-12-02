import asyncio
import io
import os
import sys
from contextlib import ExitStack
from typing import Final, Literal, TextIO, cast, get_args

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

MODE = Literal["allow", "hold", "lost", "error", "oversized", "malformed"]
NAME: Final[str] = "mcp__kora_pi_witness__probe"
DESCRIPTION: Final[str] = "Return the fixed Pi MCP witness response."
RESULT: Final[str] = "pi-mcp-witness-result-2ae8"
STDERR: Final[str] = "pi-mcp-witness-stderr-1423"
MALFORMED: Final[bytes] = b"{pi-mcp-witness-malformed-08fc}\n"
LINE_LIMIT: Final[int] = 8192


def definition() -> types.Tool:
    return types.Tool(
        name=NAME,
        description=DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    )


class ReceiptInput(io.TextIOBase):
    def __init__(self, descriptor: int) -> None:
        self._receipt = descriptor
        self._listed = False

    def readline(self, size: int = -1, /) -> str:
        line = sys.stdin.buffer.readline(
            LINE_LIMIT + 1 if size < 0 else min(size, LINE_LIMIT + 1)
        )
        if line:
            if self._listed:
                os.write(self._receipt, b"C")
            if len(line) > LINE_LIMIT or not line.endswith(b"\n"):
                raise ValueError("pi_mcp_witness_input")
            self._listed = self._listed or b'"method":"tools/list"' in line
        return line.decode("utf-8")


async def serve(mode: MODE, receipt: int, barrier: int) -> None:
    count = 0
    with ExitStack() as owners:
        wire = os.dup(sys.stdout.fileno())
        owners.callback(os.close, wire)

        async def list_tools(
            _context: object, _params: types.PaginatedRequestParams | None
        ) -> types.ListToolsResult:
            if mode == "oversized":
                os.write(wire, b"x" * (LINE_LIMIT + 1))
            elif mode == "malformed":
                os.write(wire, MALFORMED)
            return types.ListToolsResult(tools=[definition()])

        async def call_tool(
            _context: object, params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            nonlocal count
            if params.name != NAME or params.arguments != {}:
                raise ValueError("pi_mcp_witness_input")
            count += 1
            os.write(receipt, b"E")
            if count != 1:
                raise ValueError("pi_mcp_witness_repeated")
            if mode == "lost":
                await asyncio.Event().wait()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=RESULT)],
                is_error=mode == "error",
            )

        server = Server[object](
            "kora_pi_mcp_witness", on_list_tools=list_tools, on_call_tool=call_tool
        )
        os.write(receipt, b"S")
        sys.stderr.write(STDERR + "\n")
        with ReceiptInput(receipt) as source:
            async with stdio_server(stdin=anyio.wrap_file(cast("TextIO", source))) as (
                read,
                write,
            ):
                await server.run(read, write, server.create_initialization_options())
    if mode == "hold":
        os.write(receipt, b"D")
        if os.read(barrier, 1) != b"R":
            raise ValueError("pi_mcp_witness_release")
    os.write(receipt, b"X")


def main() -> None:
    selected, receipt, barrier = sys.argv[1:]
    if selected not in get_args(MODE):
        raise ValueError("pi_mcp_witness_mode")
    with ExitStack() as owners:
        descriptor = int(receipt)
        control = int(barrier)
        owners.callback(os.close, descriptor)
        if control >= 0:
            owners.callback(os.close, control)
        asyncio.run(serve(cast(MODE, selected), descriptor, control))


if __name__ == "__main__":
    main()
