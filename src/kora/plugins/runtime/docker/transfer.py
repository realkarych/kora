import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from kora.ir.json import MAX_CANONICAL_BYTES
from kora.plugins.runtime.docker.archive import OUTPUTS, REQUEST
from kora.plugins.runtime.docker.engine import ArchiveEngine
from kora.plugins.runtime.docker.verifier import VerificationError
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import NANOSECONDS_PER_SECOND, remaining_ns, thresholds
from kora.protocols.runtime import TransferItem


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


async def collect_request(
    item: TransferItem,
    chunks: AsyncIterator[bytes],
    expected_digest: str,
    ctx: ProtocolContext,
    timeout: float,
) -> bytes:
    if (
        item.kind != "input"
        or item.name != REQUEST
        or not 0 < item.size <= MAX_CANONICAL_BYTES
    ):
        raise VerificationError("transfer_refused")
    if item.sha256 != expected_digest:
        raise VerificationError("integrity_error")
    if ctx.deadline is not None:
        sample = ctx.clock.sample()
        deadline = thresholds(ctx.deadline, sample).interrupt_at_ns
        remaining = remaining_ns(deadline, sample.monotonic_ns)
        if not remaining:
            raise VerificationError("deadline_expired")
        timeout = min(timeout, remaining / NANOSECONDS_PER_SECOND)
    data = bytearray()
    try:
        async with asyncio.timeout(timeout):
            async for chunk in chunks:
                if type(chunk) is not bytes or not chunk:
                    raise VerificationError("transfer_refused")
                if len(data) + len(chunk) > item.size:
                    raise VerificationError("integrity_error")
                data.extend(chunk)
    except TimeoutError:
        raise VerificationError("deadline_expired") from None
    except (OSError, ValueError):
        raise VerificationError("transfer_refused") from None
    payload = bytes(data)
    if len(payload) != item.size or _digest(payload) != expected_digest:
        raise VerificationError("integrity_error")
    return payload


@dataclass(frozen=True)
class Workspace:
    engine: ArchiveEngine
    container_id: str
    user: str
    request_digest: str
    verify: Callable[[], None]

    def _read(self) -> dict[str, bytes]:
        self.verify()
        files = self.engine.get_work_files(self.container_id, self.user)
        self.verify()
        return files

    def check_prepared(self, request: bytes | None = None) -> None:
        files = self._read()
        payload = files.pop(REQUEST, None)
        if (
            payload is None
            or _digest(payload) != self.request_digest
            or (request is not None and payload != request)
            or files != dict.fromkeys(OUTPUTS, b"")
        ):
            raise VerificationError("integrity_error")

    def prepare(self, request: bytes) -> None:
        current = self._read()
        if current:
            if current != {REQUEST: request, **dict.fromkeys(OUTPUTS, b"")}:
                raise VerificationError("workload_conflict")
            return
        self.engine.put_request(self.container_id, request, self.user)
        self.check_prepared(request)

    def _manifest(self, files: dict[str, bytes]) -> dict[str, str]:
        if files.keys() != {REQUEST, *OUTPUTS}:
            raise VerificationError("transfer_refused")
        manifest = {key: _digest(data) for key, data in files.items()}
        if manifest[REQUEST] != self.request_digest:
            raise VerificationError("integrity_error")
        return manifest

    def read_output(self, name: str, seals: dict[str, dict[str, str]]) -> bytes:
        if self.container_id not in seals:
            seals.setdefault(self.container_id, self._manifest(self._read()))
        files = self._read()
        if self._manifest(files) != seals.get(self.container_id):
            raise VerificationError("integrity_error")
        return files[name]
