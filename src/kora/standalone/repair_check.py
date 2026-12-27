import asyncio
import json
import os
import re
import secrets
import socket
import stat
import struct
import sys
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import ClassVar, Literal

from kora.ir.vcs_ref_json import decode_strict_json
from kora.observability.errors import clear_exception_details, raise_safe
from kora.runner import peers
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity, FilesystemError
from kora.runner.identity import NativeIdentityReader

FILE_BYTES = 64 * 1024
PROPOSAL_BYTES = 4 * 1024
REPORT_BYTES = 2 * 1024
LINE_BYTES = 512 * 1024
RESPONSE_FIELDS = {
    "version",
    "nonce",
    "check_sha256",
    "original_sha256",
    "proposal_sha256",
    "status",
    "replacement",
    "report",
}
Reason = Literal[
    "invalid_input",
    "untrusted_socket",
    "unavailable",
    "timeout",
    "invalid_response",
    "binding_mismatch",
    "not_reproduced",
    "rejected",
]


class RepairCheckRefused(ValueError):
    def __init__(self, reason: Reason) -> None:
        self.reason: Reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True, repr=False)
class CheckResult:
    replacement: bytes | None
    report: str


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
        raise RepairCheckRefused("untrusted_socket")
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
        raise_safe(RepairCheckRefused("untrusted_socket"))
    raise RepairCheckRefused("untrusted_socket")


def _verify_peer(endpoint: socket.socket) -> None:
    source = peers.DarwinSource if sys.platform == "darwin" else peers.CredentialSource
    try:
        peer = source(NativeIdentityReader()).credentials(endpoint)
        peers.checked_peer(peer.uid, peer.pid)
    except (peers.PeerRefused, OSError, ValueError, struct.error):
        raise_safe(RepairCheckRefused("untrusted_socket"))


def _text(value: bytes, limit: int) -> str:
    if type(value) is not bytes or len(value) > limit or b"\x00" in value:
        raise RepairCheckRefused("invalid_input")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        raise_safe(RepairCheckRefused("invalid_input"))


async def _read_line(endpoint: socket.socket) -> bytearray:
    loop = asyncio.get_running_loop()
    data = bytearray()
    while chunk := await loop.sock_recv(
        endpoint, min(65536, LINE_BYTES + 1 - len(data))
    ):
        if len(data) + len(chunk) > LINE_BYTES or data.endswith(b"\n"):
            raise RepairCheckRefused("invalid_response")
        if b"\r" in chunk or b"\n" in chunk[:-1]:
            raise RepairCheckRefused("invalid_response")
        data.extend(chunk)
    if not data.endswith(b"}\n") or not data.startswith(b"{"):
        raise RepairCheckRefused("invalid_response")
    return data


def _result(
    line: bytearray, nonce: str, digest: str, original: bytes, proposal: bytes | None
) -> CheckResult:
    reply = decode_strict_json(line, LINE_BYTES, 1)
    if not isinstance(reply, dict) or reply.keys() != RESPONSE_FIELDS:
        raise RepairCheckRefused("invalid_response")
    if (
        type(reply["version"]) is not int
        or reply["version"] != 1
        or reply["nonce"] != nonce
        or reply["check_sha256"] != digest
        or reply["original_sha256"] != sha256(original).hexdigest()
        or reply["proposal_sha256"]
        != (None if proposal is None else sha256(proposal).hexdigest())
    ):
        raise RepairCheckRefused("binding_mismatch")
    report = reply["report"]
    if (
        not isinstance(report, str)
        or not report.strip()
        or not report.isprintable()
        or len(report.encode("utf-8")) > REPORT_BYTES
    ):
        raise RepairCheckRefused("invalid_response")
    status, replacement = reply["status"], reply["replacement"]
    if status == "verified" and proposal is not None and isinstance(replacement, str):
        changed = replacement.encode("utf-8")
        if len(changed) <= FILE_BYTES and changed != original:
            return CheckResult(changed, report)
    elif replacement is None:
        if status == "reproduced" and proposal is None:
            return CheckResult(None, report)
        if status == "not_reproduced" and proposal is None:
            raise RepairCheckRefused("not_reproduced")
        if status == "rejected":
            raise RepairCheckRefused("rejected")
    raise RepairCheckRefused("invalid_response")


@dataclass(frozen=True, slots=True, repr=False)
class RepairCheck:
    path: Path
    digest: str
    _expected: _Site = field(init=False)
    _timeout_seconds: ClassVar[float] = 30.0

    def __post_init__(self) -> None:
        if type(self.digest) is not str or not re.fullmatch(
            "[0-9a-f]{64}", self.digest
        ):
            raise RepairCheckRefused("invalid_input")
        object.__setattr__(self, "_expected", _site(self.path))

    def _verify_site(self) -> None:
        if _site(self.path) != self._expected:
            raise RepairCheckRefused("untrusted_socket")

    async def _exchange(
        self, original: bytes, proposal: bytes | None, deadline: float
    ) -> CheckResult:
        nonce = secrets.token_hex(16)
        request = {
            "version": 1,
            "nonce": nonce,
            "check_sha256": self.digest,
            "original": _text(original, FILE_BYTES),
            "proposal": None if proposal is None else _text(proposal, PROPOSAL_BYTES),
        }
        line = (
            json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            + b"\n"
        )
        if len(line) > LINE_BYTES:
            raise RepairCheckRefused("invalid_input")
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
            endpoint.shutdown(socket.SHUT_WR)
            reply = await _read_line(endpoint)
        self._verify_site()
        result = _result(reply, nonce, self.digest, original, proposal)
        if loop.time() >= deadline:
            raise TimeoutError
        return result

    async def check(self, *, original: bytes, proposal: bytes | None) -> CheckResult:
        """Send one bound check to the configured local verifier."""
        deadline = asyncio.get_running_loop().time() + self._timeout_seconds
        reason: Reason
        try:
            async with asyncio.timeout_at(deadline):
                return await self._exchange(original, proposal, deadline)
        except asyncio.CancelledError as cancelled:
            clear_exception_details(cancelled)
            del self, original, proposal
            raise
        except RepairCheckRefused as error:
            reason = error.reason
        except TimeoutError:
            reason = "timeout"
        except OSError:
            reason = "unavailable"
        del self, original, proposal
        raise_safe(RepairCheckRefused(reason))
