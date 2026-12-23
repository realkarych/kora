import asyncio
import base64
import json
import socketserver
import tempfile
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from kora.plugins.runtime.docker import EngineClient

CONTAINER = "b" * 64
ENDPOINT = f"/v1.45/containers/{CONTAINER}/archive?path=%2Fwork"
STAT: dict[str, object] = {
    "name": "work",
    "size": 4096,
    "mode": (1 << 31) | 0o755,
    "linkTarget": "",
}
UPGRADE = (
    b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\n"
    b"Content-Type: application/vnd.docker.multiplexed-stream\r\nUpgrade: tcp\r\n\r\n"
)
Peer = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def frame(kind: int, payload: bytes) -> bytes:
    return bytes([kind, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


@asynccontextmanager
async def peer_socket(peer: Peer) -> AsyncGenerator[str, None]:
    connected = asyncio.Event()

    async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            path = f"POST /v1.45/containers/{CONTAINER}/attach?"
            assert header.startswith(
                (path + "stream=1&stdin=1&stdout=1&stderr=1 HTTP/1.1\r\n").encode()
            )
            assert b"Connection: Upgrade\r\nUpgrade: tcp\r\n" in header
            await peer(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks.create_task(run(reader, writer))
        connected.set()

    with tempfile.TemporaryDirectory(prefix="ka-") as root:
        path = str(Path(root) / "sock")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            async with await asyncio.start_unix_server(accept, path):
                yield path
                await connected.wait()


@contextmanager
def engine_peer(
    body: bytes,
    *,
    headers: tuple[tuple[str, str], ...] = (),
    directory: dict[str, object] | None = STAT,
    status: int = 200,
    limit: int = 262_144,
) -> Generator[tuple[EngineClient, list[tuple[str, str, str, bytes]]]]:
    calls: list[tuple[str, str, str, bytes]] = []

    class Peer(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def reply(self) -> None:
            size = int(self.headers.get("Content-Length", "0"))
            content_type = self.headers.get("Content-Type", "")
            calls.append((self.command, self.path, content_type, self.rfile.read(size)))
            self.send_response(status)
            self.send_header("Connection", "close")
            if directory is not None:
                encoded = base64.b64encode(json.dumps(directory).encode()).decode()
                self.send_header("X-Docker-Container-Path-Stat", encoded)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = reply
        do_PUT = reply

    with tempfile.TemporaryDirectory(prefix="kd-") as root:
        path = Path(root) / "archive.sock"
        with socketserver.UnixStreamServer(str(path), Peer) as server:
            server.timeout = 2
            worker = threading.Thread(target=server.handle_request)
            worker.start()
            try:
                yield EngineClient.from_path(path, max_response_bytes=limit), calls
            finally:
                worker.join(timeout=5)
                assert not worker.is_alive()
