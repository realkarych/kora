from base64 import b64decode, b64encode
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.models.errors import WireRecord
from kora.models.graphs import Sha256Hex
from kora.models.launchable_graphs import GraphName
from kora.models.run_events import AttemptIdentity, EventNodePath, RunIdentity

MAX_PATCH_BYTES = 8 * 1024**2
PATCH_CHUNK_BYTES = 192 * 1024
PATCH_PAGE_BYTES = 1024**2
PatchOffset = Annotated[
    StrictInt, Field(ge=0, lt=MAX_PATCH_BYTES, multiple_of=PATCH_CHUNK_BYTES)
]
PatchSize = Annotated[StrictInt, Field(ge=0, le=MAX_PATCH_BYTES)]
PatchBase = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")]


class RunPatchesQuery(WireRecord):
    attempt_id: AttemptIdentity | None = None
    offset: PatchOffset | None = None

    @model_validator(mode="after")
    def require_explicit_download(self) -> Self:
        if (self.attempt_id is None) != (self.offset is None):
            raise ValueError("Specify both the attempt and byte offset.")
        return self


class PatchSummary(WireRecord):
    attempt_id: AttemptIdentity
    node_path: EventNodePath
    base_rev: PatchBase
    size_bytes: PatchSize
    sha256: Sha256Hex
    empty: StrictBool
    availability: Literal["worker_only", "available", "expired", "restricted"]

    @model_validator(mode="after")
    def check_empty(self) -> Self:
        if self.empty != (self.size_bytes == 0) or self.empty != (
            self.sha256 == sha256(b"").hexdigest()
        ):
            raise ValueError("Inconsistent patch size or digest.")
        return self


class PatchChunk(WireRecord):
    offset: PatchOffset
    data_base64: Annotated[
        StrictStr, Field(max_length=4 * (PATCH_CHUNK_BYTES // 3), repr=False)
    ]
    next_offset: PatchOffset | None

    def decode(self) -> bytes:
        try:
            data = b64decode(self.data_base64, validate=True)
        except ValueError:
            raise ValueError("Invalid patch encoding.") from None
        if b64encode(data).decode("ascii") != self.data_base64:
            raise ValueError("Noncanonical patch encoding.")
        return data


class RunPatches(WireRecord):
    namespace: GraphName
    run_id: RunIdentity
    items: Annotated[tuple[PatchSummary, ...], Field(max_length=512)]
    chunk: PatchChunk | None

    @model_validator(mode="after")
    def check_page(self) -> Self:
        identities = [item.attempt_id for item in self.items]
        if identities != sorted(set(identities)):
            raise ValueError("Inconsistent patch order.")
        page = self.chunk
        if page is None:
            return self
        if len(self.items) != 1 or self.items[0].availability != "available":
            raise ValueError("A patch page requires one available attempt.")
        item = self.items[0]
        size = item.size_bytes
        data = page.decode()
        end = min(page.offset + PATCH_CHUNK_BYTES, size)
        if (
            page.offset >= max(1, size)
            or len(data) != end - page.offset
            or page.next_offset != (end if end < size else None)
            or len(data) == size
            and sha256(data).hexdigest() != item.sha256
        ):
            raise ValueError("Inconsistent patch page.")
        return self
