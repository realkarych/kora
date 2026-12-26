import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import cast
from urllib.parse import parse_qs, urlsplit

import pytest
from obstore.exceptions import NotSupportedError
from obstore.store import S3Store

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.storage_support import content_address, digest
from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.plugins.storage.s3_objects import MAX_LIST_LIMIT, S3Objects
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import (
    MAX_STORAGE_METADATA,
    ContentAddress,
    ContentRef,
    StorageIdentity,
    StoragePage,
)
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


def content_key(identity: StorageIdentity, payload_digest: str) -> str:
    prefix = identity.metadata_digest()[7:]
    hex_digest = payload_digest[7:]
    return f"{prefix}/sha256/{hex_digest[:2]}/{hex_digest[2:4]}/{hex_digest}"


def list_xml(entries: Sequence[tuple[str, int]]) -> bytes:
    items = b"".join(
        (
            b"<Contents><Key>"
            + key.encode("ascii")
            + b"</Key><LastModified>2026-01-01T00:00:00.000Z</LastModified>"
            + b"<ETag>&quot;example&quot;</ETag><Size>"
            + str(size).encode("ascii")
            + b"</Size></Contents>"
        )
        for key, size in entries
    )
    return (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        b"<Name>artifacts</Name>"
        b"<KeyCount>" + str(len(entries)).encode("ascii") + b"</KeyCount>"
        b"<MaxKeys>1000</MaxKeys>"
        b"<IsTruncated>false</IsTruncated>" + items + b"</ListBucketResult>"
    )


def cursor_key(page: StoragePage) -> str:
    if page.next_cursor is None:
        raise ValueError("expected a next_cursor")
    return page.next_cursor.last_key


def request_target(request: bytes) -> str:
    return request.split(b" ", 2)[1].decode("ascii")


def query_version(request: bytes) -> str | None:
    values = parse_qs(urlsplit(request_target(request)).query).get("versionId")
    return values[0] if values else None


def write_head_response(writer: Writer, size: int, headers: tuple[bytes, ...]) -> None:
    block = (
        b"HTTP/1.1 200 OK\r\n"
        + b"".join(header + b"\r\n" for header in headers)
        + f"Content-Length: {size}\r\n\r\n".encode("ascii")
    )
    writer.write(block)


@dataclass
class ObjectPeer:
    requests: list[bytes] = field(default_factory=list[bytes])
    metadata: tuple[bytes, ...] = ()
    version: bytes = b"example"
    payload: bytes = DATA
    versions: dict[bytes, tuple[bytes, tuple[bytes, ...]]] = field(
        default_factory=dict[bytes, tuple[bytes, tuple[bytes, ...]]]
    )
    present: bool = False
    head_size: int | None = None
    delete_error: bytes | None = None
    list_entries: tuple[tuple[str, int], ...] = ()
    on_put: bytes | None = None
    ignore_version_query: bool = False
    missing_pinned_version: bool = False
    overwrite_same_metadata: bool = False

    async def serve(self, reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        self.requests.append(request)
        target = request_target(request)
        if request.startswith(b"PUT "):
            if self.present:
                reply(writer, b"", b"HTTP/1.1 412 Precondition Failed", headers=CLOSE)
                return
            headers = request.split(b"\r\n\r\n")[0]
            self.metadata = tuple(
                line
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"x-amz-meta-")
            )
            self.present = True
            self.versions[self.version] = (self.payload, self.metadata)
            version = (b"x-amz-version-id: " + self.version,)
            if self.on_put is not None:
                self.version = self.on_put
                if not self.overwrite_same_metadata:
                    self.payload = b"y" * len(DATA)
                    self.metadata = (
                        b"x-amz-meta-kora-source: sha256:" + b"f" * 64,
                        b"x-amz-meta-kora-address: sha256:" + b"e" * 64,
                    )
                self.versions[self.version] = (self.payload, self.metadata)
                self.on_put = None
            reply(writer, b"", headers=ENTITY + version)
            return
        if request.startswith(b"POST ") and "?delete" in target:
            raw_body = request.split(b"\r\n\r\n", 1)[1]
            start = raw_body.find(b"<Key>")
            end = raw_body.find(b"</Key>")
            key_bytes = raw_body[start + 5 : end] if start != -1 and end != -1 else b"k"
            if self.delete_error is not None:
                body = (
                    b'<?xml version="1.0" encoding="UTF-8"?>'
                    b'<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    b"<Error><Key>"
                    + key_bytes
                    + b"</Key><Code>AccessDenied</Code><Message>"
                    + self.delete_error
                    + b"</Message></Error></DeleteResult>"
                )
                reply(
                    writer,
                    body,
                    headers=CLOSE + (b"Content-Type: application/xml",),
                )
                return
            self.present = False
            body = (
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                b"<Deleted><Key>" + key_bytes + b"</Key></Deleted></DeleteResult>"
            )
            reply(writer, body, headers=CLOSE + (b"Content-Type: application/xml",))
            return
        if request.startswith(b"GET ") and "list-type=2" in target:
            query = parse_qs(urlsplit(target).query)
            offset = query.get("start-after", [None])[0]
            filtered = tuple(
                entry
                for entry in self.list_entries
                if offset is None or entry[0] > offset
            )
            reply(
                writer,
                list_xml(filtered),
                headers=CLOSE + (b"Content-Type: application/xml",),
            )
            return
        if not self.present:
            reply(writer, b"", b"HTTP/1.1 404 Not Found", headers=CLOSE)
            return
        requested = query_version(request)
        if requested is not None and self.missing_pinned_version:
            reply(writer, b"", b"HTTP/1.1 404 Not Found", headers=CLOSE)
            return
        if (
            requested is not None
            and not self.ignore_version_query
            and requested.encode("ascii") in self.versions
        ):
            chosen_version = requested.encode("ascii")
            chosen_payload, chosen_metadata = self.versions[chosen_version]
        else:
            chosen_version = self.version
            chosen_payload, chosen_metadata = self.payload, self.metadata
        headers = ENTITY + (b"x-amz-version-id: " + chosen_version,) + chosen_metadata
        if request.startswith(b"HEAD "):
            reported = len(chosen_payload) if self.head_size is None else self.head_size
            write_head_response(writer, reported, headers)
            return
        if b"\r\nrange: bytes=8192-16383\r\n" in request.lower():
            extent = f"Content-Range: bytes 8192-16383/{len(chosen_payload)}".encode()
            reply(
                writer,
                chosen_payload[8192:16384],
                b"HTTP/1.1 206 Partial Content",
                headers=headers + (extent,),
            )
            return
        reply(writer, chosen_payload, headers=headers)


class UnsupportedVersionStore:
    def __init__(self, *, omit_receipt_version: bool = False) -> None:
        self.omit_receipt_version = omit_receipt_version
        self.get_calls = 0

    async def put_async(
        self,
        path: str,
        file: bytes,
        *,
        attributes: Mapping[str, str] | None = None,
        mode: str | None = None,
        use_multipart: bool | None = None,
    ) -> dict[str, str | None]:
        return {} if self.omit_receipt_version else {"version": "v1"}

    async def get_async(
        self,
        path: str,
        *,
        options: Mapping[str, object] | None = None,
    ) -> object:
        self.get_calls += 1
        raise NotSupportedError("versioned get unavailable")


class UnpinnedGetStore:
    def __init__(self) -> None:
        self.get_calls = 0

    async def put_async(
        self,
        path: str,
        file: bytes,
        *,
        attributes: Mapping[str, str] | None = None,
        mode: str | None = None,
        use_multipart: bool | None = None,
    ) -> dict[str, str | None]:
        return {"version": "v1"}

    async def get_async(self, path: str) -> object:
        self.get_calls += 1
        raise AssertionError("unpinned fallback must not run")


@pytest.mark.asyncio
async def test_range_verifies_incarnation_and_object_size(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()
    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        copied = await client.copy(ctx, SOURCE, DATA)

        section = await client.read_range(ctx, copied, 8192, 8192)
        server.version = b"replacement"
        with pytest.raises(KoraProtocolError) as failure:
            await client.read_range(ctx, copied, 8192, 8192)

    assert section == DATA[8192:16384]
    assert failure.value.code == "storage_identity"
    assert len(server.requests) == 4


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
    assert query_version(server.requests[1]) == "example"
    for request in server.requests:
        if request.startswith(b"PUT "):
            assert b"\r\nif-none-match: *\r\n" in request.lower()
            assert request.endswith(DATA)
        assert urlsplit(request_target(request)).path.endswith(
            SOURCE.address.payload_digest[7:]
        )


@pytest.mark.asyncio
async def test_copy_pins_observed_version_across_concurrent_overwrite(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer(version=b"v1+a/b=c", on_put=b"v2")

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        copied = await client.copy(ctx, SOURCE, DATA)

    assert len(server.requests) == 2
    assert b"versionId=v1%2Ba%2Fb%3Dc" in server.requests[1].splitlines()[0]
    expected_incarnation = sha256(
        f"{SOURCE.metadata_digest()}:v1+a/b=c".encode("ascii")
    ).hexdigest()
    assert copied.object_incarnation == expected_incarnation


@pytest.mark.asyncio
async def test_copy_refuses_when_server_ignores_pinned_version(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer(
        version=b"v1",
        on_put=b"v2",
        ignore_version_query=True,
        overwrite_same_metadata=True,
    )

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.copy(ctx, SOURCE, DATA)

    assert query_version(server.requests[1]) == "v1"


@pytest.mark.asyncio
async def test_copy_refuses_missing_pinned_version(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer(version=b"v1", missing_pinned_version=True)

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError) as failure:
            await client.copy(ctx, SOURCE, DATA)

    assert failure.value.code == "storage_unavailable"
    assert failure.value.retryable is False
    assert failure.value.__context__ is None
    assert query_version(server.requests[1]) == "v1"


@pytest.mark.asyncio
async def test_copy_refuses_when_versioned_get_is_unsupported(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    fake = UnsupportedVersionStore()
    client = S3Objects(cast("S3Store", fake), INSTALLATION, ctx.namespace_id)

    with pytest.raises(KoraProtocolError) as failure:
        await client.copy(ctx, SOURCE, DATA)

    assert failure.value.code == "storage_unavailable"
    assert failure.value.retryable is False
    assert failure.value.__context__ is None
    assert fake.get_calls == 1


@pytest.mark.asyncio
async def test_copy_refuses_when_store_omits_version_option_support(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    fake = UnpinnedGetStore()
    client = S3Objects(cast("S3Store", fake), INSTALLATION, ctx.namespace_id)

    with pytest.raises(TypeError):
        await client.copy(ctx, SOURCE, DATA)

    assert fake.get_calls == 0


@pytest.mark.asyncio
async def test_copy_refuses_missing_receipt_version(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)
    fake = UnsupportedVersionStore(omit_receipt_version=True)
    client = S3Objects(cast("S3Store", fake), INSTALLATION, ctx.namespace_id)

    with pytest.raises(KoraProtocolError) as failure:
        await client.copy(ctx, SOURCE, DATA)

    assert failure.value.code == "storage_unavailable"
    assert fake.get_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, MAX_LOGICAL_BYTES + 1])
async def test_copy_refuses_out_of_bounds_size_before_io(
    kora_capture: Capture, size: int
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()
    oversized = SOURCE.model_copy(update={"total_size": size})

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.copy(ctx, oversized, DATA)

    assert server.requests == []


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
async def test_read_missing_object_returns_storage_unavailable(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        copied = await client.copy(ctx, SOURCE, DATA)
        server.present = False

        with pytest.raises(KoraProtocolError) as failure:
            await client.read(ctx, copied)

    assert failure.value.code == "storage_unavailable"
    assert failure.value.retryable is False
    assert failure.value.__context__ is None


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
async def test_exists_uses_head_and_validates_bounds(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        address = ContentAddress(
            version=1,
            storage_identity=client.identity(),
            payload_digest=SOURCE.address.payload_digest,
        )

        absent = await client.exists(address, ctx)
        copied = await client.copy(ctx, SOURCE, DATA)
        found = await client.exists(copied.address, ctx)
        server.head_size = MAX_LOGICAL_BYTES + 1
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.exists(copied.address, ctx)
        server.head_size = 0
        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.exists(copied.address, ctx)
        with pytest.raises(KoraProtocolError, match="storage_identity"):
            await client.exists(SOURCE.address, ctx)

    assert absent is None
    assert found == copied
    assert server.requests[0].startswith(b"HEAD ")
    assert server.requests[3].startswith(b"HEAD ")


@pytest.mark.asyncio
async def test_delete_checks_incarnation_and_redacts_errors(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        copied = await client.copy(ctx, SOURCE, DATA)
        mismatched = copied.model_copy(update={"object_incarnation": "other"})

        with pytest.raises(KoraProtocolError, match="storage_identity"):
            await client.delete(ctx, mismatched)
        server.delete_error = b"private-delete-secret"
        with pytest.raises(KoraProtocolError) as failure:
            await client.delete(ctx, copied)
        server.delete_error = None
        deleted = await client.delete(ctx, copied)
        already_gone = await client.delete(ctx, copied)

    assert failure.value.code == "storage_io"
    assert failure.value.__context__ is None
    assert "private" not in str(failure.value)
    assert deleted is True
    assert already_gone is False
    assert sum(1 for req in server.requests if req.startswith(b"POST ")) == 2


@pytest.mark.asyncio
async def test_list_objects_is_bounded_ordered_and_scoped(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        identity = client.identity()
        digests = sorted(digest(bytes([index])) for index in range(3))
        server.list_entries = tuple(
            (content_key(identity, value), index + 1)
            for index, value in enumerate(digests)
        )

        page_one = await client.list_objects(ctx, limit=2)
        page_two = await client.list_objects(ctx, offset=cursor_key(page_one), limit=2)

    assert len(page_one.entries) == 2
    assert page_one.entries[0].key == server.list_entries[0][0]
    assert page_one.entries[1].key == server.list_entries[1][0]
    assert page_one.next_cursor is not None
    assert page_one.next_cursor.last_key == page_one.entries[1].key
    assert len(page_two.entries) == 1
    assert page_two.entries[0].key == server.list_entries[2][0]
    assert page_two.next_cursor is None
    assert "list-type=2" in request_target(server.requests[0])


@pytest.mark.asyncio
async def test_list_objects_splits_pages_within_storage_metadata_limit(
    kora_capture: Capture,
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()
    pages: list[StoragePage] = []

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        identity = client.identity()
        digests = sorted(
            digest(f"item-{index}".encode("ascii")) for index in range(100)
        )
        server.list_entries = tuple(
            (content_key(identity, value), MAX_LOGICAL_BYTES - index)
            for index, value in enumerate(digests)
        )

        offset: str | None = None
        while True:
            page = await client.list_objects(ctx, offset=offset, limit=MAX_LIST_LIMIT)
            pages.append(page)
            if page.next_cursor is None:
                break
            offset = page.next_cursor.last_key

    collected = tuple(
        (entry.key, entry.size) for page in pages for entry in page.entries
    )
    assert len(pages) >= 2
    assert pages[-1].next_cursor is None
    assert all(page.next_cursor is not None for page in pages[:-1])
    assert all(len(page.canonical_bytes()) <= MAX_STORAGE_METADATA for page in pages)
    assert collected == server.list_entries


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, MAX_LIST_LIMIT + 1])
async def test_list_objects_refuses_invalid_limit_before_io(
    kora_capture: Capture, limit: int
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError, match="storage_range"):
            await client.list_objects(ctx, limit=limit)

    assert server.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_offset", ["foreign/sha256/aa/bb/" + "a" * 64, "../escape"]
)
async def test_list_objects_refuses_foreign_offset_before_io(
    kora_capture: Capture, bad_offset: str
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError, match="storage_path"):
            await client.list_objects(ctx, offset=bad_offset, limit=2)

    assert server.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["foreign", "order", "duplicate", "shard", "size"])
async def test_list_objects_refuses_corrupt_entries(
    kora_capture: Capture, fault: str
) -> None:
    ctx = context_for(kora_capture)
    server = ObjectPeer()

    async with peer(server.serve) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)
        identity = client.identity()
        first_key = content_key(identity, digest(b"a"))
        second_key = content_key(identity, digest(b"b"))
        ordered = sorted((first_key, second_key))
        if fault == "foreign":
            server.list_entries = (("other/sha256/aa/aa/" + "a" * 64, 1),)
        elif fault == "order":
            server.list_entries = ((ordered[1], 1), (ordered[0], 1))
        elif fault == "duplicate":
            server.list_entries = ((ordered[0], 1), (ordered[0], 1))
        elif fault == "shard":
            wrong_hex = "f" * 64
            prefix = identity.metadata_digest()[7:]
            server.list_entries = ((f"{prefix}/sha256/00/00/{wrong_hex}", 1),)
        else:
            server.list_entries = ((ordered[0], MAX_LOGICAL_BYTES + 1),)

        with pytest.raises(KoraProtocolError, match="storage_integrity"):
            await client.list_objects(ctx, limit=10)

    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_list_objects_redacts_provider_errors(kora_capture: Capture) -> None:
    ctx = context_for(kora_capture)

    async def deny(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(
            writer,
            b"private-list-secret",
            b"HTTP/1.1 403 Forbidden",
            headers=CLOSE,
        )

    async with peer(deny) as endpoint:
        client = objects(endpoint.url, ctx.namespace_id)

        with pytest.raises(KoraProtocolError) as failure:
            await client.list_objects(ctx, limit=2)

    assert failure.value.code == "storage_io"
    assert failure.value.__context__ is None
    assert "private" not in str(failure.value)


def test_identity_is_stable_and_namespace_scoped() -> None:
    fake = cast("S3Store", UnsupportedVersionStore())
    first = S3Objects(fake, INSTALLATION, "alpha")
    same = S3Objects(fake, INSTALLATION, "alpha")
    other_namespace = S3Objects(fake, INSTALLATION, "beta")
    other_install = S3Objects(
        fake, StorageIdentity(version=1, store_id="other"), "alpha"
    )

    identities = (
        first.identity(),
        same.identity(),
        other_namespace.identity(),
        other_install.identity(),
    )

    assert identities[0] == identities[1]
    assert identities[0] != identities[2]
    assert identities[0] != identities[3]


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
            server.present = True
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
