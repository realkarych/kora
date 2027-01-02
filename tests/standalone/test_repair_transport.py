import asyncio
import socket

import pytest
from typing_extensions import Buffer

from kora.ir.json import JsonObject
from kora.standalone.repair_transport import RepairTransport, TransportRefused
from tests.standalone.repair_socket import Peer, encode, peer

__all__ = ["peer"]

REQUEST: JsonObject = {"request": "check"}
RESPONSE: JsonObject = {"result": "complete"}


class FastReplyLoop(asyncio.SelectorEventLoop):
    def __init__(self, peer: Peer, reply: bytes) -> None:
        super().__init__()
        self.peer = peer
        self.reply = reply
        self.requests: list[bytes] = []

    async def sock_sendall(self, sock: socket.socket, data: Buffer) -> None:
        await super().sock_sendall(sock, data)
        with await self.peer.accept() as endpoint:
            line = bytearray()
            while not line.endswith(b"\n"):
                chunk = await self.sock_recv(endpoint, 65536)
                assert chunk
                line.extend(chunk)
            self.requests.append(bytes(line))
            await super().sock_sendall(endpoint, self.reply)


def test_receive_reply_when_peer_closes_before_write_shutdown(peer: Peer) -> None:
    transport = RepairTransport(peer.path)
    loop = FastReplyLoop(peer, encode(RESPONSE))

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        result = runner.run(transport.exchange(REQUEST, loop.time() + 3))

    assert result == RESPONSE
    assert loop.requests == [encode(REQUEST)]


@pytest.mark.parametrize("reply", [b"", encode(RESPONSE)[:-1], encode(RESPONSE) * 2])
def test_early_close_still_requires_one_complete_reply(
    peer: Peer, reply: bytes
) -> None:
    transport = RepairTransport(peer.path)
    loop = FastReplyLoop(peer, reply)

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        with pytest.raises(TransportRefused) as refused:
            runner.run(transport.exchange(REQUEST, loop.time() + 3))

    assert refused.value.reason == "invalid_response"
    assert loop.requests == [encode(REQUEST)]
