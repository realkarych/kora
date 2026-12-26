import asyncio
from collections.abc import AsyncGenerator, Callable
from secrets import token_hex
from typing import Protocol

from httpx import AsyncByteStream

from kora.models.request_uploads import (
    REQUEST_UPLOAD_META_BYTES,
    RequestUploadData,
    RequestUploadRecover,
)
from kora.protocols.storage_models import MAX_CHUNK_BYTES


class RequestPartSource(Protocol):
    async def read(self, maximum: int, /) -> bytes: ...

    async def aclose(self) -> None: ...


class RequestSourceOwner:
    def __init__(self, source: RequestPartSource) -> None:
        self.source: RequestPartSource | None = source
        self.closing: asyncio.Task[bool] | None = None

    def close(self) -> asyncio.Task[bool]:
        if self.closing is None:
            self.closing = asyncio.create_task(self._close())
        return self.closing

    def prepare_shutdown(self) -> None:
        if self.source is not None and self.closing is not None and self.closing.done():
            self.closing = None

    async def _close(self) -> bool:
        if self.source is not None:
            try:
                await self.source.aclose()
            except (OSError, asyncio.CancelledError):
                return False
            self.source = None
        return True


class RequestUploadStreamIncomplete(ValueError):
    pass


class RequestUploadBody(AsyncByteStream):
    def __init__(
        self,
        request: RequestUploadData | RequestUploadRecover,
        owner: RequestSourceOwner | None,
    ) -> None:
        if isinstance(request, RequestUploadData) != (owner is not None):
            raise RequestUploadStreamIncomplete
        self._admitted: Callable[[], bool] | None = None
        meta = request.model_dump_json().encode("utf-8")
        if len(meta) > REQUEST_UPLOAD_META_BYTES:
            raise ValueError("The upload metadata exceeds its size limit.")
        boundary = token_hex(24)
        marker = f"--{boundary}".encode("ascii")
        self._start = (
            marker + b'\r\nContent-Disposition: form-data; name="meta"\r\n'
            b"Content-Type: application/json\r\n\r\n" + meta
        )
        self._end = b"\r\n" + marker + b"--\r\n"
        size = 0
        if isinstance(request, RequestUploadData):
            self._start += (
                b"\r\n" + marker + b'\r\nContent-Disposition: form-data; name="payload"'
                b"\r\nContent-Type: application/octet-stream\r\n\r\n"
            )
            size = request.size
        self._size = size
        self.owner = owner
        self.headers: tuple[tuple[str, str], tuple[str, str]] = (
            ("Content-Type", f"multipart/form-data; boundary={boundary}"),
            ("Content-Length", str(len(self._start) + size + len(self._end))),
        )

    def bind(self, admitted: Callable[[], bool]) -> None:
        self._admitted = admitted

    def _require_admitted(self) -> None:
        if self._admitted is None or not self._admitted():
            raise RequestUploadStreamIncomplete

    async def __aiter__(self) -> AsyncGenerator[bytes]:
        yield self._start
        source = self.owner.source if self.owner is not None else None
        if source is not None:
            remaining = self._size
            while remaining:
                window = min(remaining, MAX_CHUNK_BYTES)
                self._require_admitted()
                chunk = await source.read(window)
                self._require_admitted()
                if type(chunk) is not bytes or not 1 <= len(chunk) <= window:
                    raise RequestUploadStreamIncomplete
                remaining -= len(chunk)
                yield chunk
            self._require_admitted()
            end = await source.read(1)
            self._require_admitted()
            if type(end) is not bytes or end:
                raise RequestUploadStreamIncomplete
        yield self._end

    def unbind(self) -> None:
        self._admitted = None
