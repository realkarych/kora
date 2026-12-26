import re
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Final, Protocol, cast

from obstore.exceptions import AlreadyExistsError, BaseError, NotSupportedError
from obstore.store import S3Store

from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.plugins.storage.errors import refuse, require_deadline
from kora.protocols.common import ProtocolContext
from kora.protocols.storage_models import (
    MAX_CHUNK_BYTES,
    ContentAddress,
    ContentRef,
    StorageIdentity,
    StoragePage,
    StorageScanCursor,
    StorageScanEntry,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, Sequence

    from obstore import GetResult, ObjectMeta


class _MetaListStore(Protocol):
    def list(
        self,
        prefix: str | None = None,
        *,
        offset: str | None = None,
        chunk_size: int = 50,
    ) -> "AsyncIterable[Sequence[ObjectMeta]]": ...


MAX_LIST_LIMIT: Final[int] = 128
_DIGEST_PATTERN: Final[re.Pattern[str]] = re.compile(r"sha256:[a-f0-9]{64}")
_HEX_DIGEST_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-f0-9]{64}")
_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(r"[!-~]{1,256}")


def _version(value: object) -> str:
    if (
        type(value) is not str
        or value == "null"
        or _VERSION_PATTERN.fullmatch(value) is None
    ):
        refuse("storage_unavailable")
    return value


def _prefix_for(identity: StorageIdentity) -> str:
    return f"{identity.metadata_digest()[7:]}/sha256/"


def _key_for_address(address: ContentAddress) -> str:
    if _DIGEST_PATTERN.fullmatch(address.payload_digest) is None:
        refuse("storage_integrity")
    digest = address.payload_digest[7:]
    return f"{_prefix_for(address.storage_identity)}{digest[:2]}/{digest[2:4]}/{digest}"


def _matches_content_key(prefix: str, key: str) -> bool:
    if not key.startswith(prefix):
        return False
    suffix = key[len(prefix) :]
    return (
        len(suffix) == 70
        and suffix[2] == "/"
        and suffix[5] == "/"
        and _HEX_DIGEST_PATTERN.fullmatch(suffix[6:]) is not None
        and suffix[:2] == suffix[6:8]
        and suffix[3:5] == suffix[8:10]
    )


def _require_size(value: object) -> int:
    if type(value) is not int or not 0 < value <= MAX_LOGICAL_BYTES:
        refuse("storage_integrity")
    return value


@dataclass(frozen=True, slots=True)
class _Object:
    address: ContentAddress
    size: int

    def __post_init__(self) -> None:
        _require_size(self.size)
        if _DIGEST_PATTERN.fullmatch(self.address.payload_digest) is None:
            refuse("storage_integrity")

    @property
    def key(self) -> str:
        return _key_for_address(self.address)

    def verify(self, data: bytes) -> None:
        if (
            type(data) is not bytes
            or len(data) != self.size
            or "sha256:" + sha256(data).hexdigest() != self.address.payload_digest
        ):
            refuse("storage_integrity")


def _verify_reference(
    target: _Object,
    result: "GetResult",
    *,
    expected: ContentRef | None = None,
    creator: str | None = None,
    version: str | None = None,
    extent: tuple[int, int] | None = None,
) -> ContentRef:
    meta = result.meta
    observed = _version(meta.get("version"))
    origin = result.attributes.get("kora-source")
    size = meta.get("size")
    if (
        type(size) is not int
        or size != target.size
        or meta.get("path") != target.key
        or result.range != (extent or (0, target.size))
        or result.attributes.get("kora-address") != target.address.metadata_digest()
        or origin is None
        or _DIGEST_PATTERN.fullmatch(origin) is None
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
    return reference


@dataclass(frozen=True, slots=True)
class S3Objects:
    """Versioned S3 object adapter scoped to one installation and namespace."""

    store: S3Store = field(repr=False)
    installation: StorageIdentity
    namespace_id: str

    def identity(self) -> StorageIdentity:
        """Return the namespace-scoped storage identity for this adapter."""
        domain = (
            self.installation.canonical_bytes() + b"\0" + self.namespace_id.encode()
        )
        return StorageIdentity(version=1, store_id=sha256(domain).hexdigest())

    def _require_namespace(self, ctx: ProtocolContext) -> StorageIdentity:
        require_deadline(ctx)
        if self.namespace_id != ctx.namespace_id:
            refuse("storage_identity")
        return self.identity()

    def _target(self, ctx: ProtocolContext, ref: ContentRef) -> _Object:
        identity = self._require_namespace(ctx)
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
        """Copy a verified local object and confirm the exact written version."""
        target = self._target(ctx, source)
        if source.address.storage_identity == target.address.storage_identity:
            refuse("storage_identity")
        target.verify(data)
        creator = source.metadata_digest()
        error_code: str | None = None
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
                version = _version(receipt.get("version"))
            require_deadline(ctx)
            result, _ = await self._read(target, creator=creator, version=version)
            return result
        except (NotSupportedError, FileNotFoundError):
            error_code = "storage_unavailable"
        except (BaseError, OSError, ValueError):
            error_code = "storage_io"
        refuse(error_code)

    async def read(self, ctx: ProtocolContext, ref: ContentRef) -> bytes:
        """Read and verify the payload bound to an existing content reference."""
        target = self._target(ctx, ref)
        if ref.address != target.address:
            refuse("storage_identity")
        error_code: str | None = None
        try:
            _, data = await self._read(target, expected=ref)
            return data
        except (NotSupportedError, FileNotFoundError):
            error_code = "storage_unavailable"
        except (BaseError, OSError, ValueError):
            error_code = "storage_io"
        refuse(error_code)

    async def read_range(
        self, ctx: ProtocolContext, ref: ContentRef, offset: int, length: int
    ) -> bytes:
        target = self._target(ctx, ref)
        if (
            ref.address != target.address
            or offset < 0
            or length <= 0
            or offset + length > target.size
        ):
            refuse("storage_range")
        extent = offset, offset + length
        try:
            result = await self.store.get_async(target.key, options={"range": extent})
            _verify_reference(target, result, expected=ref, extent=extent)
            body = bytearray()
            async for chunk in result.stream(min_chunk_size=MAX_CHUNK_BYTES):
                if not 0 < len(chunk) <= length - len(body):
                    refuse("storage_integrity")
                body.extend(chunk)
            if len(body) != length:
                refuse("storage_integrity")
            return bytes(body)
        except (NotSupportedError, FileNotFoundError):
            refuse("storage_unavailable")
        except (BaseError, OSError, ValueError):
            refuse("storage_io")

    async def _head(self, key: str) -> "GetResult | None":
        error_code: str | None = None
        try:
            return await self.store.get_async(key, options={"head": True})
        except FileNotFoundError:
            return None
        except NotSupportedError:
            error_code = "storage_unavailable"
        except (BaseError, OSError, ValueError):
            error_code = "storage_io"
        refuse(error_code)

    async def exists(
        self, address: ContentAddress, ctx: ProtocolContext
    ) -> ContentRef | None:
        """Check current object metadata without downloading payload bytes."""
        identity = self._require_namespace(ctx)
        if address.storage_identity != identity:
            refuse("storage_identity")
        result = await self._head(_key_for_address(address))
        if result is None:
            return None
        size = _require_size(result.meta.get("size"))
        return _verify_reference(_Object(address, size), result)

    async def delete(self, ctx: ProtocolContext, ref: ContentRef) -> bool:
        """Verify the current object incarnation and request deletion of its key."""
        target = self._target(ctx, ref)
        if ref.address != target.address:
            refuse("storage_identity")
        result = await self._head(target.key)
        if result is None:
            return False
        _verify_reference(target, result, expected=ref)
        require_deadline(ctx)
        error_code: str | None = None
        try:
            await self.store.delete_async(target.key)
            return True
        except NotSupportedError:
            error_code = "storage_unavailable"
        except (BaseError, OSError, ValueError):
            error_code = "storage_io"
        refuse(error_code)

    async def list_objects(
        self,
        ctx: ProtocolContext,
        *,
        offset: str | None = None,
        limit: int = MAX_LIST_LIMIT,
    ) -> StoragePage:
        """List a bounded, strictly ordered page of namespace content objects."""
        identity = self._require_namespace(ctx)
        if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
            refuse("storage_range")
        prefix = _prefix_for(identity)
        if offset is not None and (
            type(offset) is not str or not _matches_content_key(prefix, offset)
        ):
            refuse("storage_path")
        entries: list[StorageScanEntry] = []
        next_cursor: StorageScanCursor | None = None
        has_more = False
        previous = offset
        error_code: str | None = None
        try:
            stream = cast("_MetaListStore", self.store).list(
                prefix, offset=offset, chunk_size=limit + 1
            )
            async for chunk in stream:
                require_deadline(ctx)
                for item in chunk:
                    path = item.get("path")
                    size = _require_size(item.get("size"))
                    if (
                        type(path) is not str
                        or not _matches_content_key(prefix, path)
                        or (previous is not None and path <= previous)
                    ):
                        refuse("storage_integrity")
                    if len(entries) == limit:
                        has_more = True
                        break
                    entry = StorageScanEntry(
                        version=1, key=path, state="content", size=size
                    )
                    candidate_cursor = StorageScanCursor(
                        version=1,
                        storage_identity=identity,
                        kind="content",
                        last_key=entry.key,
                    )
                    try:
                        StoragePage(
                            version=1,
                            storage_identity=identity,
                            kind="content",
                            entries=(*entries, entry),
                            next_cursor=candidate_cursor,
                        )
                    except ValueError:
                        if not entries:
                            refuse("storage_integrity")
                        has_more = True
                        break
                    entries.append(entry)
                    next_cursor = candidate_cursor
                    previous = path
                if has_more:
                    break
        except (NotSupportedError, FileNotFoundError):
            error_code = "storage_unavailable"
        except (BaseError, OSError, ValueError):
            error_code = "storage_io"
        if error_code is not None:
            refuse(error_code)
        return StoragePage(
            version=1,
            storage_identity=identity,
            kind="content",
            entries=tuple(entries),
            next_cursor=next_cursor if has_more else None,
        )

    async def _read(
        self,
        target: _Object,
        *,
        expected: ContentRef | None = None,
        creator: str | None = None,
        version: str | None = None,
    ) -> tuple[ContentRef, bytes]:
        if version is None:
            result = await self.store.get_async(target.key)
        else:
            result = await self.store.get_async(
                target.key, options={"version": version}
            )
        reference = _verify_reference(
            target, result, expected=expected, creator=creator, version=version
        )
        body = bytearray()
        async for chunk in result.stream(min_chunk_size=MAX_CHUNK_BYTES):
            if not 0 < len(chunk) <= target.size - len(body):
                refuse("storage_integrity")
            body.extend(chunk)
        data = bytes(body)
        target.verify(data)
        return reference, data
