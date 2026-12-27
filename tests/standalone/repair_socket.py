import asyncio
import json
import socket
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.ir.json import JsonObject, parse_json_object


def listen(listener: socket.socket, path: Path) -> None:
    listener.bind(str(path))
    path.chmod(0o600)
    listener.listen()
    listener.setblocking(False)


@dataclass(frozen=True)
class Peer:
    path: Path
    listener: socket.socket

    async def accept(self) -> socket.socket:
        loop = asyncio.get_running_loop()
        endpoint, _ = await asyncio.wait_for(loop.sock_accept(self.listener), 3)
        return endpoint

    async def answer(self, reply: Callable[[JsonObject], bytes]) -> JsonObject:
        with await self.accept() as endpoint:
            request = await receive(endpoint)
            await asyncio.get_running_loop().sock_sendall(endpoint, reply(request))
        return request


@pytest.fixture
def peer() -> Iterator[Peer]:
    with TemporaryDirectory(dir=Path("/", "tmp")) as directory:
        root = Path(directory).resolve() / "private"
        root.mkdir(mode=0o700)
        path = root / "checker.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listen(listener, path)
            yield Peer(path, listener)


def encode(record: JsonObject) -> bytes:
    return (
        json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    )


async def receive(endpoint: socket.socket) -> JsonObject:
    loop = asyncio.get_running_loop()
    line = bytearray()
    async with asyncio.timeout(3):
        while chunk := await loop.sock_recv(endpoint, 65536):
            line.extend(chunk)
            assert len(line) <= 512 * 1024
    request = parse_json_object(json.loads(line))
    assert line == encode(request)
    return request
