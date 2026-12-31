import asyncio
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import certifi
import pytest

from kora.plugins.vcs.git.github_http import (
    MAX_RESPONSE_BYTES,
    GitHubExchange,
    GitHubTransportError,
    HostResponse,
    github_exchange,
)
from tests.support.github_app_host import WireRequest
from tests.support.https_fixture import Body, Redirect, create_authority, https_server

BEARER = "ghs-synthetic-http-credential"
PATH = "/repos/owner/repository/pulls"


def test_github_transport_refuses_wrong_peer_before_sending_credentials(
    tmp_path: Path,
) -> None:
    authority = create_authority(tmp_path)

    async def send(origin: str, tls: ssl.SSLContext) -> None:
        async with github_exchange(origin, tls, BEARER) as exchange:
            await exchange.get(PATH)

    with https_server(authority, [Body(200, b"[]")]) as host:
        trusted = ssl.create_default_context(cafile=authority.bundle)
        untrusted = ssl.create_default_context(cafile=certifi.where())
        wrong_name = f"https://localhost:{host.netloc.rsplit(':', 1)[1]}"

        with pytest.raises(GitHubTransportError):
            asyncio.run(send(wrong_name, trusted))
        with pytest.raises(GitHubTransportError):
            asyncio.run(send(host.url(""), untrusted))

        assert host.requests == []


def test_github_transport_does_not_follow_redirect(tmp_path: Path) -> None:
    authority = create_authority(tmp_path)
    tls = ssl.create_default_context(cafile=authority.bundle)

    async def send(origin: str) -> HostResponse:
        async with github_exchange(origin, tls, BEARER) as exchange:
            return await exchange.get(PATH)

    with (
        https_server(authority, [Body(200, b"[]")]) as other,
        https_server(authority, [Redirect(other.url(PATH))]) as host,
    ):
        response = asyncio.run(send(host.url("")))

        assert response == HostResponse(302, None)
        assert len(host.requests) == 1
        assert host.requests[0].authorization
        assert other.requests == []


def test_github_transport_refuses_oversized_response(tmp_path: Path) -> None:
    authority = create_authority(tmp_path)
    tls = ssl.create_default_context(cafile=authority.bundle)
    payload = b'"' + b"a" * MAX_RESPONSE_BYTES + b'"'

    async def send(origin: str) -> HostResponse:
        async with github_exchange(origin, tls, BEARER) as exchange:
            return await exchange.get(PATH)

    with https_server(authority, [Body(200, payload)]) as host:
        response = asyncio.run(send(host.url("")))

        assert response == HostResponse(200, None)
        assert len(host.requests) == 1


@dataclass
class HeldPeer:
    stage: Literal["tls", "get", "post", "history", "recheck"]
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            if self.stage != "tls":
                await WireRequest.read(reader)
                status = b"201 Created" if self.stage == "post" else b"200 OK"
                writer.write(
                    b"HTTP/1.1 " + status + b"\r\nContent-Length: 128\r\n\r\n["
                )
                await writer.drain()
            else:
                await reader.readexactly(1)
            self.entered.set()
            await reader.read()
        except ConnectionResetError:
            return
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionResetError:
                pass
            self.finished.set()


@pytest.mark.parametrize("stage", ["tls", "get", "post", "history", "recheck"])
def test_github_transport_cancellation_closes_the_active_socket(
    tmp_path: Path, stage: Literal["tls", "get", "post", "history", "recheck"]
) -> None:
    authority = create_authority(tmp_path)
    tls = ssl.create_default_context(cafile=authority.bundle)

    async def inspect() -> tuple[bool, bool]:
        peer = HeldPeer(stage)
        server = await asyncio.start_server(
            peer.serve,
            "127.0.0.1",
            0,
            ssl=authority.context if stage != "tls" else None,
        )
        port = server.sockets[0].getsockname()[1]

        async def send() -> None:
            async with github_exchange(
                f"https://127.0.0.1:{port}", tls, BEARER
            ) as exchange:
                if stage == "history":
                    await exchange.issue_history("owner", "repository", None)
                elif stage == "recheck":
                    await exchange.recheck_issues("owner", "repository", (None,))
                elif stage == "post":
                    await exchange.post(PATH, {})
                else:
                    await exchange.get(PATH)

        async with asyncio.timeout(10), server:
            task = asyncio.create_task(send())
            try:
                await peer.entered.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await peer.finished.wait()
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        return peer.finished.is_set(), task.cancelled()

    peer_finished, task_cancelled = asyncio.run(inspect())

    assert peer_finished
    assert task_cancelled


def wire(
    body: bytes,
    *,
    status: int = 200,
    fields: bytes = b"",
    header_size: int | None = None,
) -> bytes:
    headers = fields + f"Content-Length: {len(body)}\r\n".encode()
    if header_size is not None:
        headers += b"X-Pad: " + b"x" * (header_size - len(headers) - 9) + b"\r\n"
        assert len(headers) == header_size
    return f"HTTP/1.1 {status} Test\r\n".encode() + headers + b"\r\n" + body


@asynccontextmanager
async def github_responses(
    root: Path, replies: list[bytes]
) -> AsyncGenerator[GitHubExchange]:
    authority = create_authority(root)
    tls = ssl.create_default_context(cafile=authority.bundle)
    expected = iter(replies)
    closed = asyncio.Event()
    peers = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal peers
        try:
            await WireRequest.read(reader)
            writer.write(next(expected))
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            peers += 1
            if peers == len(replies):
                closed.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=authority.context)
    port = server.sockets[0].getsockname()[1]
    async with server:
        async with github_exchange(
            f"https://127.0.0.1:{port}", tls, BEARER
        ) as exchange:
            yield exchange
        async with asyncio.timeout(10):
            await closed.wait()
    assert peers == len(replies)


@pytest.mark.asyncio
async def test_history_posts_never_acknowledge_a_create(tmp_path: Path) -> None:
    replies = [
        wire(b"{}", status=201),
        wire(b"{}", status=302, fields=b"Location: /other\r\n"),
        wire(b"{}", fields=b"Content-Encoding: gzip\r\n"),
        wire(b'{"data":null,"data":{}}'),
        wire(b"{}", status=200),
        wire(b"{}", status=201),
    ]
    async with github_responses(tmp_path, replies) as host:
        mistaken = await host.issue_history("owner", "repository", None)
        acknowledged = host.acknowledged_create
        redirect = await host.recheck_issues("owner", "repository", (None,))
        encoded = await host.issue_history("owner", "repository", None)
        duplicate = await host.recheck_issues("owner", "repository", (None,))
        wrong_status = await host.post(PATH, {})
        created = await host.post(PATH, {})

    assert mistaken == HostResponse(201, None)
    assert not acknowledged
    assert redirect == HostResponse(302, None)
    assert encoded == duplicate == wrong_status == HostResponse(200, None)
    assert created == HostResponse(201, {})
    assert host.acknowledged_create


@pytest.mark.asyncio
async def test_graphql_response_bounds(tmp_path: Path) -> None:
    replies = [
        wire(b"{}", header_size=32768),
        wire(b"{}", header_size=32769),
        wire(b"{}" + b" " * (2**20 - 2)),
        wire(b"{}" + b" " * (2**20 - 1)),
        wire(b"{}" + b" " * (2**22 - 2)),
        wire(b"{}" + b" " * (2**22 - 1)),
        wire(b"[" * 16 + b"]" * 16),
        wire(b"[" * 17 + b"]" * 17),
        wire(b"[" + b"0," * 32767 + b"0]"),
        wire(b"[" + b"0," * 32768 + b"0]"),
    ]
    async with github_responses(tmp_path, replies) as host:
        discovery = [
            await host.issue_history("owner", "repository", None) for _ in range(4)
        ]
        checks = [
            await host.recheck_issues("owner", "repository", (None,)) for _ in range(6)
        ]

    outcomes = [entry.value is not None for entry in discovery + checks]
    assert outcomes == [True, False] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [0, 1])
async def test_history_and_rest_have_independent_cumulative_limits(
    tmp_path: Path, extra: int
) -> None:
    def padded(size: int) -> bytes:
        return wire(b"{}" + b" " * (size - 2 - 64), header_size=64)

    page = padded(2**20)
    batch = padded(2**22)
    replies = [page] * 4 + [batch] * 6 + [padded(2**22 + extra)]
    replies += [page] * 3 + [padded(2**20 + extra)]
    async with github_responses(tmp_path, replies) as host:
        pages = [
            await host.issue_history("owner", "repository", None) for _ in range(4)
        ]
        checks = [
            await host.recheck_issues("owner", "repository", (None,)) for _ in range(7)
        ]
        with pytest.raises(GitHubTransportError):
            await host.issue_history("owner", "repository", None)
        rest = [await host.get(PATH) for _ in range(4)]
        with pytest.raises(GitHubTransportError):
            await host.get(PATH)

    assert all(entry.value == {} for entry in pages + checks[:-1] + rest[:-1])
    assert checks[-1] == rest[-1] == HostResponse(200, None if extra else {})
