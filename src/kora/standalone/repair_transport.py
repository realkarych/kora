import asyncio
import errno
import json
import os
import socket
import stat
import struct
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import decode_strict_json
from kora.observability.errors import raise_safe
from kora.runner import peers
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity, FilesystemError
from kora.runner.identity import NativeIdentityReader

LINE_BYTES = 512 * 1024
TransportReason = Literal["invalid_input", "untrusted_socket", "invalid_response"]


class TransportRefused(ValueError):
    def __init__(self, reason: TransportReason) -> None:
        self.reason: TransportReason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True, repr=False)
class _Site:
    ancestors: tuple[DirectoryIdentity, ...]
    device: int
    inode: int
    changed: int


def _site(path: object) -> _Site:
    if (
        not isinstance(path, Path)
        or path.anchor != "/"
        or not path.parent.name
        or ".." in path.parts
        or not str(path).isprintable()
        or len(os.fsencode(path)) > 100
    ):
        raise TransportRefused("untrusted_socket")
    try:
        with closing(
            DirectoryAnchor.open_path(path.parent, stable_placement=True)
        ) as parent:
            node = os.stat(path.name, dir_fd=parent.descriptor, follow_symlinks=False)
            if (
                stat.S_ISSOCK(node.st_mode)
                and stat.S_IMODE(node.st_mode) == 0o600
                and node.st_uid == os.getuid()
                and node.st_nlink == 1
            ):
                return _Site(
                    parent.ancestors, node.st_dev, node.st_ino, node.st_ctime_ns
                )
    except (FilesystemError, OSError, ValueError):
        raise_safe(TransportRefused("untrusted_socket"))
    raise TransportRefused("untrusted_socket")


def _verify_peer(endpoint: socket.socket) -> None:
    source = peers.DarwinSource if sys.platform == "darwin" else peers.CredentialSource
    try:
        peer = source(NativeIdentityReader()).credentials(endpoint)
        peers.checked_peer(peer.uid, peer.pid)
    except (peers.PeerRefused, OSError, ValueError, struct.error):
        raise_safe(TransportRefused("untrusted_socket"))


async def _read_line(endpoint: socket.socket) -> bytearray:
    loop = asyncio.get_running_loop()
    data = bytearray()
    while chunk := await loop.sock_recv(
        endpoint, min(65536, LINE_BYTES + 1 - len(data))
    ):
        if len(data) + len(chunk) > LINE_BYTES or data.endswith(b"\n"):
            raise TransportRefused("invalid_response")
        if b"\r" in chunk or b"\n" in chunk[:-1]:
            raise TransportRefused("invalid_response")
        data.extend(chunk)
    if not data.endswith(b"}\n") or not data.startswith(b"{"):
        raise TransportRefused("invalid_response")
    return data


@dataclass(frozen=True, slots=True, repr=False)
class RepairTransport:
    path: Path
    _expected: _Site = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_expected", _site(self.path))

    def _verify_site(self) -> None:
        if _site(self.path) != self._expected:
            raise TransportRefused("untrusted_socket")

    async def exchange(self, request: JsonObject, deadline: float) -> JsonObject:
        async with asyncio.timeout_at(deadline):
            return await self._exchange(request, deadline)

    async def _exchange(self, request: JsonObject, deadline: float) -> JsonObject:
        line = (
            json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            + b"\n"
        )
        if len(line) > LINE_BYTES:
            raise TransportRefused("invalid_input")
        loop = asyncio.get_running_loop()
        self._verify_site()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint:
            endpoint.setblocking(False)
            await loop.sock_connect(endpoint, str(self.path))
            _verify_peer(endpoint)
            self._verify_site()
            if loop.time() >= deadline:
                raise TimeoutError
            await loop.sock_sendall(endpoint, line)
            try:
                endpoint.shutdown(socket.SHUT_WR)
            except OSError as error:
                if error.errno != errno.ENOTCONN:
                    raise
            reply = await _read_line(endpoint)
        self._verify_site()
        decoded = decode_strict_json(reply, LINE_BYTES, 1)
        if not isinstance(decoded, dict):
            raise TransportRefused("invalid_response")
        if loop.time() >= deadline:
            raise TimeoutError
        return decoded
