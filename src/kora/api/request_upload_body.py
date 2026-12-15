from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from email.message import Message
from typing import Final, Self

from anyio import CancelScope
from starlette.requests import ClientDisconnect

from kora.db.completion import complete
from kora.ir.graph_json import ObjectReader
from kora.models.request_uploads import (
    REQUEST_UPLOAD_META_BYTES,
    REQUEST_UPLOAD_REQUEST,
    RequestUploadData,
    RequestUploadRecover,
)
from kora.protocols.storage_models import MAX_CHUNK_BYTES

_HEADER_BYTES: Final[int] = 1024
_BOUNDARY = re.compile(r"[0-9A-Za-z'()+_,./:=? -]{1,70}")


class RequestUploadBodyRejected(ValueError):
    pass


class RequestUploadInterrupted(ValueError):
    pass


class RequestUploadDeadline(RequestUploadInterrupted):
    pass


class RequestUploadDisconnected(RequestUploadInterrupted):
    pass


def _boundary(content_type: str) -> bytes:
    if len(content_type) > _HEADER_BYTES or not content_type.isascii():
        raise RequestUploadBodyRejected
    header = Message()
    header["Content-Type"] = content_type
    parameters = header.get_params()
    if (
        header.get_content_type() != "multipart/form-data"
        or not parameters
        or len(parameters) != 2
        or parameters[1][0] != "boundary"
    ):
        raise RequestUploadBodyRejected
    value = header.get_boundary()
    if value is None or value.endswith(" ") or _BOUNDARY.fullmatch(value) is None:
        raise RequestUploadBodyRejected
    return b"--" + value.encode("ascii")


def _named_part(value: bytes, name: str) -> bool:
    if not value or not all(byte == 9 or 0x20 <= byte <= 0x7E for byte in value):
        return False
    header = Message()
    header["Content-Disposition"] = value.decode("ascii")
    parameters = header.get_params(header="Content-Disposition")
    if header.get_content_disposition() != "form-data" or not parameters:
        return False
    names = [item for field, item in parameters[1:] if field == "name"]
    return names == [name]


class RequestUploadBody:
    def __init__(
        self,
        content_type: str,
        source: AsyncGenerator[bytes],
        receive_limit: int,
        *,
        deadline: float | None = None,
        require_current: Callable[[], None] | None = None,
    ) -> None:
        if not 1 <= receive_limit <= MAX_CHUNK_BYTES:
            raise RequestUploadBodyRejected
        self._marker = _boundary(content_type)
        self._source = source
        self._receive_limit = receive_limit
        self._deadline = deadline
        self._require_current = require_current
        self._buffer = bytearray()
        self._source_lock = asyncio.Lock()
        self._receiving: asyncio.Task[object] | None = None
        self._stopped = False
        self._close_task: asyncio.Task[None] | None = None
        self.payload_boundary = b"\r\n" + self._marker

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        with CancelScope(shield=True):
            await complete(self._close_task)

    async def _close(self) -> None:
        async with self._source_lock:
            try:
                await self._source.aclose()
            finally:
                self._buffer.clear()

    async def open(self) -> RequestUploadRecovery | RequestUploadPayload:
        self.require_current()
        await self.require(self._marker + b"\r\n")
        await self._headers("meta")
        raw = await self._split(self.payload_boundary, REQUEST_UPLOAD_META_BYTES)
        try:
            request = REQUEST_UPLOAD_REQUEST.validate_python(
                ObjectReader(raw.decode("utf-8"), allow_whitespace=True).object()
            )
        except (ValueError, RecursionError):
            raise RequestUploadBodyRejected from None
        if isinstance(request, RequestUploadRecover):
            return RequestUploadRecovery(request, self)
        return RequestUploadPayload(request, self)

    async def _headers(self, name: str) -> None:
        raw = await self._split(b"\r\n\r\n", _HEADER_BYTES)
        matched = False
        content_type = False
        for line in raw.split(b"\r\n"):
            field, separator, value = line.partition(b":")
            field, value = field.lower(), value.strip(b" \t")
            if not separator:
                raise RequestUploadBodyRejected
            if field == b"content-disposition" and not matched:
                if not _named_part(value, name):
                    raise RequestUploadBodyRejected
                matched = True
            elif field == b"content-type" and not content_type:
                if not value or not all(
                    byte == 9 or 0x20 <= byte <= 0x7E for byte in value
                ):
                    raise RequestUploadBodyRejected
                content_type = True
            else:
                raise RequestUploadBodyRejected
        if not matched:
            raise RequestUploadBodyRejected

    async def _receive(self) -> bool:
        async with self._source_lock:
            if self._close_task is not None:
                raise RequestUploadBodyRejected
            self.require_current()
            self._receiving = asyncio.current_task()
            try:
                async with asyncio.timeout_at(self._deadline):
                    chunk = await anext(self._source, None)
            except TimeoutError:
                self.require_current()
                raise RequestUploadDeadline from None
            except ClientDisconnect:
                self.require_current()
                raise RequestUploadDisconnected from None
            finally:
                self._receiving = None
            self.require_current()
            if chunk is None:
                return False
            if len(chunk) > self._receive_limit:
                raise RequestUploadBodyRejected
            self._buffer.extend(chunk)
        return True

    def limit_deadline(self, deadline: float) -> None:
        self._deadline = (
            deadline if self._deadline is None else min(self._deadline, deadline)
        )

    def require_current(self) -> None:
        if self._stopped:
            raise asyncio.CancelledError
        if self._require_current is not None:
            self._require_current()
        if (
            self._deadline is not None
            and asyncio.get_running_loop().time() >= self._deadline
        ):
            raise RequestUploadDeadline

    def interrupt_receive(self) -> None:
        self._stopped = True
        if self._receiving is not None:
            self._receiving.cancel()

    async def _split(self, delimiter: bytes, limit: int) -> bytes:
        start = 0
        while True:
            end = self._buffer.find(delimiter, start)
            if 0 <= end <= limit:
                value = bytes(self._buffer[:end])
                del self._buffer[: end + len(delimiter)]
                return value
            if end > limit or len(self._buffer) >= limit + len(delimiter):
                raise RequestUploadBodyRejected
            start = max(start, len(self._buffer) - len(delimiter) + 1)
            if not await self._receive():
                raise RequestUploadBodyRejected

    async def require(self, value: bytes) -> None:
        while len(self._buffer) < len(value):
            if not await self._receive():
                raise RequestUploadBodyRejected
        if not self._buffer.startswith(value):
            raise RequestUploadBodyRejected
        del self._buffer[: len(value)]

    async def payload_chunk(self, maximum: int) -> bytes:
        while len(self._buffer) < maximum:
            if not await self._receive():
                raise RequestUploadBodyRejected
        with memoryview(self._buffer) as pending, pending[:maximum] as accepted:
            value = bytes(accepted)
        del self._buffer[:maximum]
        return value

    async def finish(self) -> None:
        self.require_current()
        await self.require(b"--")
        if await self._has_bytes():
            await self.require(b"\r\n")
            if await self._has_bytes():
                raise RequestUploadBodyRejected

    async def _has_bytes(self) -> bool:
        while not self._buffer:
            if not await self._receive():
                return False
        return True

    async def finish_payload(self) -> None:
        await self.require(self.payload_boundary)
        await self.finish()

    async def open_payload(self) -> None:
        await self.require(b"\r\n")
        await self._headers("payload")


class RequestUploadRecovery:
    def __init__(self, request: RequestUploadRecover, body: RequestUploadBody) -> None:
        self.request = request
        self._body = body

    async def require_complete(self) -> None:
        await self._body.finish()

    def limit_deadline(self, deadline: float) -> None:
        self._body.limit_deadline(deadline)


class RequestUploadPayload:
    def __init__(self, request: RequestUploadData, body: RequestUploadBody) -> None:
        self.request = request
        self._body = body
        self._boundary = body.payload_boundary
        self._tail: bytes = b""
        self._remaining = request.size
        self._digest = hashlib.sha256()
        self._opened = False
        self._eof = False
        self._closed = False

    def limit_deadline(self, deadline: float) -> None:
        self._body.limit_deadline(deadline)

    def interrupt_receive(self) -> None:
        self._body.interrupt_receive()

    async def read(self, maximum: int) -> bytes:
        if (
            self._closed
            or type(maximum) is not int
            or not 1 <= maximum <= MAX_CHUNK_BYTES
        ):
            raise RequestUploadBodyRejected
        self._body.require_current()
        if not self._opened:
            await self._body.open_payload()
            self._opened = True
        if self._remaining:
            chunk = await self._body.payload_chunk(min(maximum, self._remaining))
            overlap = len(self._boundary) - 1
            start = self._tail + chunk[:overlap]
            if self._boundary in start or self._boundary in chunk:
                raise RequestUploadBodyRejected
            self._tail = chunk[-overlap:] if len(chunk) >= overlap else start[-overlap:]
            self._remaining -= len(chunk)
            self._digest.update(chunk)
            return chunk
        if not self._eof:
            await self._body.finish_payload()
            if "sha256:" + self._digest.hexdigest() != self.request.digest:
                raise RequestUploadBodyRejected
            self._eof = True
        return b""

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        chunk = await self.read(MAX_CHUNK_BYTES)
        if not chunk:
            raise StopAsyncIteration
        return chunk

    async def aclose(self) -> None:
        self._closed = True
        await self._body.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object,
    ) -> None:
        await self.aclose()
