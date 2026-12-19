import re
from dataclasses import dataclass, field
from hashlib import sha256

from obstore.exceptions import AlreadyExistsError, BaseError
from obstore.store import S3Store

from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.plugins.storage.errors import refuse, require_deadline
from kora.protocols.common import ProtocolContext
from kora.protocols.storage_models import (
    MAX_CHUNK_BYTES,
    ContentAddress,
    ContentRef,
    StorageIdentity,
)


def _version(value: object) -> str:
    if (
        type(value) is not str
        or value == "null"
        or not re.fullmatch(r"[!-~]{1,256}", value)
    ):
        refuse("storage_unavailable")
    return value


@dataclass(frozen=True, slots=True)
class _Object:
    address: ContentAddress
    size: int

    def __post_init__(self) -> None:
        if (
            type(self.size) is not int
            or not 0 < self.size <= MAX_LOGICAL_BYTES
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", self.address.payload_digest)
        ):
            refuse("storage_integrity")

    @property
    def key(self) -> str:
        prefix = self.address.storage_identity.metadata_digest()[7:]
        digest = self.address.payload_digest[7:]
        return f"{prefix}/sha256/{digest[:2]}/{digest[2:4]}/{digest}"

    def verify(self, data: bytes) -> None:
        if (
            type(data) is not bytes
            or len(data) != self.size
            or "sha256:" + sha256(data).hexdigest() != self.address.payload_digest
        ):
            refuse("storage_integrity")


@dataclass(frozen=True, slots=True)
class S3Objects:
    store: S3Store = field(repr=False)
    installation: StorageIdentity
    namespace_id: str

    def _target(self, ctx: ProtocolContext, ref: ContentRef) -> _Object:
        require_deadline(ctx)
        if self.namespace_id != ctx.namespace_id:
            refuse("storage_identity")
        domain = (
            self.installation.canonical_bytes() + b"\0" + self.namespace_id.encode()
        )
        identity = StorageIdentity(version=1, store_id=sha256(domain).hexdigest())
        return _Object(
            ContentAddress(
                version=1,
                storage_identity=identity,
                payload_digest=ref.address.payload_digest,
            ),
            ref.total_size,
        )

    async def copy(
        self, ctx: ProtocolContext, source: ContentRef, data: bytes
    ) -> ContentRef:
        target = self._target(ctx, source)
        if source.address.storage_identity == target.address.storage_identity:
            refuse("storage_identity")
        target.verify(data)
        creator = source.metadata_digest()
        try:
            try:
                receipt = await self.store.put_async(
                    target.key,
                    data,
                    attributes={
                        "kora-address": target.address.metadata_digest(),
                        "kora-source": creator,
                    },
                    mode="create",
                    use_multipart=False,
                )
            except AlreadyExistsError:
                version = None
            else:
                version = _version(receipt["version"])
            require_deadline(ctx)
            result, _ = await self._read(target, creator=creator, version=version)
            return result
        except (BaseError, OSError, ValueError):
            pass
        refuse("storage_io")

    async def read(self, ctx: ProtocolContext, ref: ContentRef) -> bytes:
        target = self._target(ctx, ref)
        if ref.address != target.address:
            refuse("storage_identity")
        try:
            _, data = await self._read(target, expected=ref)
            return data
        except (BaseError, OSError, ValueError):
            pass
        refuse("storage_io")

    async def _read(
        self,
        target: _Object,
        *,
        expected: ContentRef | None = None,
        creator: str | None = None,
        version: str | None = None,
    ) -> tuple[ContentRef, bytes]:
        result = await self.store.get_async(target.key)
        meta = result.meta
        observed = _version(meta["version"])
        origin = result.attributes.get("kora-source")
        if (
            meta["size"] != target.size
            or meta["path"] != target.key
            or result.range != (0, target.size)
            or result.attributes.get("kora-address") != target.address.metadata_digest()
            or origin is None
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", origin)
            or (creator is not None and origin != creator)
            or (version is not None and version != observed)
        ):
            refuse("storage_integrity")
        incarnation = sha256(f"{origin}:{observed}".encode("ascii")).hexdigest()
        reference = ContentRef(
            version=1,
            address=target.address,
            object_incarnation=incarnation,
            total_size=target.size,
        )
        if expected is not None and expected != reference:
            refuse("storage_identity")
        body = bytearray()
        async for chunk in result.stream(min_chunk_size=MAX_CHUNK_BYTES):
            if not 0 < len(chunk) <= target.size - len(body):
                refuse("storage_integrity")
            body.extend(chunk)
        data = bytes(body)
        target.verify(data)
        return reference, data
