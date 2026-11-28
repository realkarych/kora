import asyncio
import fcntl
import os
import socket
import stat
import sys
import termios
from asyncio import selector_events, sslproto
from asyncio.trsock import TransportSocket
from dataclasses import dataclass
from typing import cast

from kora.api.live_response import LiveResponseInterrupted, LiveResponseRefusal

_SELECTOR_SOCKET = cast(
    "type[asyncio.Transport] | None",
    getattr(selector_events, "_SelectorSocketTransport", None),
)
_TLS_APPLICATION = cast(
    "type[asyncio.Transport] | None",
    getattr(sslproto, "_SSLProtocolTransport", None),
)
_DARWIN_SO_NWRITE: int = 0x1024


@dataclass(frozen=True)
class SendQueues:
    tls: int
    selector: int
    native: int


def _unavailable() -> LiveResponseInterrupted:
    return LiveResponseInterrupted(LiveResponseRefusal.UNAVAILABLE)


def _borrow(transport: asyncio.Transport) -> TransportSocket:
    borrowed: object = transport.get_extra_info("socket")
    if type(borrowed) is not TransportSocket:
        raise _unavailable()
    if (
        borrowed.family != socket.AF_INET
        or borrowed.type != socket.SOCK_STREAM
        or borrowed.proto not in {0, socket.IPPROTO_TCP}
    ):
        raise _unavailable()
    return borrowed


@dataclass(frozen=True)
class SocketIdentity:
    descriptor: int
    device: int
    inode: int

    @classmethod
    def capture(cls, borrowed: TransportSocket) -> "SocketIdentity":
        descriptor = borrowed.fileno()
        if descriptor < 0:
            raise _unavailable()
        try:
            identity = os.fstat(descriptor)
        except OSError:
            raise _unavailable() from None
        if not stat.S_ISSOCK(identity.st_mode):
            raise _unavailable()
        return cls(descriptor, identity.st_dev, identity.st_ino)


def _socket_addresses(borrowed: TransportSocket) -> tuple[object, object]:
    try:
        local: object = borrowed.getsockname()
        peer: object = borrowed.getpeername()
    except OSError:
        raise _unavailable() from None
    return local, peer


def _selector_transport(transport: asyncio.Transport) -> asyncio.Transport:
    if type(transport) is _SELECTOR_SOCKET:
        return transport
    if type(transport) is not _TLS_APPLICATION:
        raise _unavailable()
    tls: object = getattr(transport, "_ssl_protocol", None)
    if type(tls) is not sslproto.SSLProtocol:
        raise _unavailable()
    lower: object = getattr(tls, "_transport", None)
    if (
        not isinstance(lower, asyncio.Transport)
        or type(lower) is not _SELECTOR_SOCKET
        or lower.get_protocol() is not tls
        or getattr(tls, "_app_transport", None) is not transport
    ):
        raise _unavailable()
    return lower


def _native_queued(borrowed: TransportSocket) -> int:
    try:
        if sys.platform == "darwin":
            return borrowed.getsockopt(socket.SOL_SOCKET, _DARWIN_SO_NWRITE)
        command: object = getattr(termios, "TIOCOUTQ", None)
        if sys.platform == "linux" and type(command) is int:
            result = fcntl.ioctl(borrowed.fileno(), command, bytes(4))
            return int.from_bytes(result, sys.byteorder, signed=True)
    except (OSError, ValueError):
        raise _unavailable() from None
    raise _unavailable()


class ConnectionSendQueues:
    def __init__(
        self, transport: asyncio.Transport, protocol: asyncio.Protocol
    ) -> None:
        self.loop = asyncio.get_running_loop()
        if (
            sys.implementation.name != "cpython"
            or sys.platform not in {"darwin", "linux"}
            or type(self.loop) is not asyncio.SelectorEventLoop
        ):
            raise _unavailable()
        self.transport = transport
        self.protocol = protocol
        self.lower = _selector_transport(transport)
        self.borrowed = _borrow(self.lower)
        self.identity = SocketIdentity.capture(self.borrowed)
        self.addresses = _socket_addresses(self.borrowed)
        self.sample()

    def _require_original(self) -> None:
        if (
            asyncio.get_running_loop() is not self.loop
            or self.transport.is_closing()
            or self.lower.is_closing()
            or _selector_transport(self.transport) is not self.lower
            or self.transport.get_protocol() is not self.protocol
            or _borrow(self.transport) is not self.borrowed
            or _borrow(self.lower) is not self.borrowed
            or SocketIdentity.capture(self.borrowed) != self.identity
        ):
            raise _unavailable()

    def sample(self) -> SendQueues:
        self._require_original()
        if _socket_addresses(self.borrowed) != self.addresses:
            raise _unavailable()
        tls = (
            0
            if self.transport is self.lower
            else self.transport.get_write_buffer_size()
        )
        selector = self.lower.get_write_buffer_size()
        native = _native_queued(self.borrowed)
        if min(tls, selector, native) < 0:
            raise _unavailable()
        return SendQueues(tls, selector, native)

    def empty(self) -> bool:
        sample = self.sample()
        return sample.tls == sample.selector == sample.native == 0

    def abort_if_owned(self) -> None:
        try:
            self._require_original()
        except LiveResponseInterrupted:
            return
        self.transport.abort()
