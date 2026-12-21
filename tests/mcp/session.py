import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from kora.ir.json import JsonObject

DEADLINE_SECONDS = 60.0
PROTOCOL_VERSION = "2025-11-25"
INITIALIZE: JsonObject = {
    "protocolVersion": PROTOCOL_VERSION,
    "capabilities": {},
    "clientInfo": {"name": "kora-test", "version": "1"},
}


def compile_parameters(path: Path, output_format: str = "json") -> JsonObject:
    return {
        "name": "kora_compile",
        "arguments": {"path": str(path), "format": output_format},
    }


@dataclass
class StdioSession:
    process: asyncio.subprocess.Process
    lines: list[JsonObject] = field(default_factory=list[JsonObject])
    sequence: int = 0

    async def initialize(self) -> None:
        await self.request("initialize", INITIALIZE)
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def send(self, message: JsonObject) -> None:
        stdin = self.process.stdin
        assert stdin is not None
        stdin.write(json.dumps(message).encode() + b"\n")
        await stdin.drain()

    async def begin_request(self, method: str, params: JsonObject) -> int:
        self.sequence += 1
        await self.send(
            {"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params}
        )
        return self.sequence

    async def receive(self) -> JsonObject:
        stdout = self.process.stdout
        assert stdout is not None
        line = await asyncio.wait_for(stdout.readline(), DEADLINE_SECONDS)
        assert line, "the server closed stdout before responding"
        message = cast("JsonObject", json.loads(line))
        self.lines.append(message)
        return message

    async def response(self, sequence: int | str) -> JsonObject:
        while True:
            message = await self.receive()
            if message.get("id") == sequence:
                return message

    async def request(self, method: str, params: JsonObject) -> JsonObject:
        return await self.response(await self.begin_request(method, params))

    async def call(self, path: Path) -> JsonObject:
        response = await self.request(
            "tools/call", {"name": "kora_deploy", "arguments": {"path": str(path)}}
        )
        return cast("JsonObject", response["result"])

    async def compile(self, path: Path, output_format: str = "json") -> JsonObject:
        response = await self.request(
            "tools/call", compile_parameters(path, output_format)
        )
        return cast("JsonObject", response["result"])

    async def close(self) -> tuple[int, bytes]:
        stdin = self.process.stdin
        assert stdin is not None
        stdin.close()
        stdout, stderr = await asyncio.wait_for(
            self.process.communicate(), DEADLINE_SECONDS
        )
        assert stdout == b""
        assert self.process.returncode is not None
        return self.process.returncode, stderr


async def start(environment: dict[str, str], server: str = "authoring") -> StdioSession:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "kora",
        "mcp",
        "--server",
        server,
        env={"PATH": os.environ["PATH"], **environment},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    session = StdioSession(process)
    await session.initialize()
    return session
