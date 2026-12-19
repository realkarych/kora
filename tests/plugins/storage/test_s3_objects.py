import asyncio
from dataclasses import dataclass, field, replace
from hashlib import sha256

import pytest
from obstore.store import S3Store

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.storage_support import content_address, digest
from kora.plugins.storage.s3_objects import S3Objects
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import ContentRef, StorageIdentity
from tests.client.support import Reader, Writer, peer, read_request, reply

DATA = b"example" * 12000
INSTALLATION = StorageIdentity(version=1, store_id="installation")
SOURCE = ContentRef(
    version=1,
    address=content_address(StorageIdentity(version=1, store_id="local"), digest(DATA)),
    object_incarnation="first",
    total_size=len(DATA),
)
CLOSE = (b"Connection: close",)
ENTITY = CLOSE + (b'ETag: "example"', b"Last-Modified: Sun, 06 Nov 1994 08:49:37 GMT")


def objects(endpoint: str, namespace: str) -> S3Objects:
    store = S3Store(
        "artifacts",
        endpoint=endpoint,
        region="us-east-1",
        access_key_id="local-test",
        secret_access_key=sha256(b"test-only").hexdigest(),
        conditional_put="etag",
        client_options={"allow_http": True, "timeout": "5s"},
        retry_config={"max_retries": 0},
    )
    return S3Objects(store, INSTALLATION, namespace)


@dataclass
class ObjectPeer:
    requests: list[bytes] = field(default_factory=list[bytes])
    metadata: tuple[bytes, ...] = ()
    version: bytes = b"example"
    payload: bytes = DATA

    async def serve(self, reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        self.requests.append(request)
        version = (b"x-amz-version-id: " + self.version,)
        if request.startswith(b"PUT "):
            if self.metadata:
                reply(writer, b"", b"HTTP/1.1 412 Precondition Failed", headers=CLOSE)
                return
            headers = request.split(b"\r\n\r\n")[0]
            self.metadata = tuple(
                line
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"x-amz-meta-")
            )
            reply(writer, b"", headers=ENTITY + version)
            return
        reply(writer, self.payload, headers=ENTITY + version + self.metadata)


@pytest.mark.asyncio
async def test_versioned_copy_reopens_and_preserves_creator(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()
    async with peer(server.serve) as endpoint:
        first = objects(endpoint.url, ctx.namespace_id)
        second = objects(endpoint.url, ctx.namespace_id)

        copied = await first.copy(ctx, SOURCE, DATA)
        replay = await second.copy(ctx, SOURCE, DATA)
        read = await second.read(ctx, copied)
        other = SOURCE.model_copy(update={"object_incarnation": "different"})
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await second.copy(ctx, other, DATA)

    assert copied == replay
    assert copied.address != SOURCE.address
    assert read == DATA
    assert len(server.requests) == 7
    for request in server.requests:
        if request.startswith(b"PUT "):
            assert b"\r\nif-none-match: *\r\n" in request.lower()
            assert request.endswith(DATA)
        assert request.split(b" ")[1].endswith(
            SOURCE.address.payload_digest[7:].encode()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["size", "hash", "version", "origin", "address", "null"]
)
async def test_changed_object_cannot_satisfy_a_reference(
    kora_capture: Capture, fault: str
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()
    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        copied = await client.copy(ctx, SOURCE, DATA)
        if fault == "size":
            server.payload += b"x"
        elif fault == "hash":
            server.payload = b"x" * len(DATA)
        elif fault in ("version", "null"):
            server.version = fault.encode()
        else:
            key = b"kora-address" if fault == "address" else b"kora-source"
            server.metadata = tuple(line for line in server.metadata if key not in line)

        with pytest.raises(KoraProtocolError) as failure:
            await client.read(ctx, copied)

    assert failure.value.code in {
        "storage_integrity",
        "storage_identity",
        "storage_unavailable",
    }


@pytest.mark.asyncio
async def test_invalid_copy_and_foreign_reads_fail_before_io(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()
    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        copied = await client.copy(ctx, SOURCE, DATA)
        foreign = replace(ctx, namespace_id="another")

        with pytest.raises(KoraProtocolError, match="storage_identity"):
            await client.read(foreign, copied)
        with pytest.raises(KoraProtocolError, match="storage_identity"):
            await replace(client, namespace_id="another").read(foreign, copied)
        with pytest.raises(KoraProtocolError, match="storage_identity"):
            await client.read(ctx, SOURCE)
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.copy(ctx, SOURCE, DATA[:-1])
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.copy(ctx, SOURCE, b"x" * len(DATA))

    assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_denied_copy_does_not_expose_provider_errors(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)

    async def deny(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(
            writer,
            b"private-provider-content",
            b"HTTP/1.1 403 Forbidden",
            headers=CLOSE,
        )

    async with peer(deny) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError) as failure:
            await client.copy(ctx, SOURCE, DATA)

    assert failure.value.code == "storage_io"
    assert failure.value.__context__ is None
    assert "private" not in str(failure.value)


@pytest.mark.asyncio
async def test_cancelled_copy_does_not_claim_closure(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)
    issued = asyncio.Event()
    closed = asyncio.Event()

    async def block(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        issued.set()
        await reader.read()
        closed.set()

    async with asyncio.timeout(10), peer(block) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        task = asyncio.create_task(client.copy(ctx, SOURCE, DATA))
        await issued.wait()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await closed.wait()

    assert task.cancelled()


@pytest.mark.asyncio
async def test_copy_refuses_unversioned_bucket(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer(version=b"null")
    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError, match="storage_unavailable"):
            await client.copy(ctx, SOURCE, DATA)

    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_lost_write_response_needs_verified_reread(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async def lose_first(reader: Reader, writer: Writer) -> None:
        if not server.requests:
            request = await read_request(reader)
            server.requests.append(request)
            server.metadata = tuple(
                line
                for line in request.split(b"\r\n\r\n")[0].split(b"\r\n")
                if line.lower().startswith(b"x-amz-meta-")
            )
            return
        await server.serve(reader, writer)

    async with peer(lose_first) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError, match="storage_io"):
            await client.copy(ctx, SOURCE, DATA)
        replay = await client.copy(ctx, SOURCE, DATA)
        data = await client.read(ctx, replay)

    assert data == DATA
    assert len(server.requests) == 4
