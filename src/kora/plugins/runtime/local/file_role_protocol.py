import hashlib
from collections.abc import Callable
from enum import IntEnum
from typing import Annotated, Literal, TypeVar, cast

from pydantic import (
    Field,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationError,
    field_validator,
)

from kora.ir.scalars import Digest
from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.plugins.runtime.local.workspace_target import (
    FILE_BYTES,
    MutationTargetProof,
    WorkspaceRootProof,
    WorkspaceTargetProof,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.lifetime_records import Generation, OperationId, Uint64
from kora.runner.channels import BoundedChannel, ChannelError, ChannelFailure, SendGuard

READ_BYTES = FILE_BYTES
MAX_REPLACEMENTS = 16
MAX_CUTOFF = 2**64 - 1
ROLE_MODULE = "kora.plugins.runtime.local.file_role"
Name = Annotated[StrictStr, StringConstraints(min_length=1, max_length=5121)]
RefusalCode = Literal["path", "spelling", "stale", "overflow", "encoding"]
Record = TypeVar("Record", bound=BoundaryModel)


class Frame(IntEnum):
    READY = 1
    PREPARE = 2
    PREPARED = 3
    COMMIT = 4
    DONE = 5
    READ_BODY = 6


LIMITS: dict[Frame, int] = {
    Frame.READY: 8192,
    Frame.PREPARE: 65536,
    Frame.PREPARED: 8192,
    Frame.COMMIT: 512,
    Frame.DONE: 8192,
    Frame.READ_BODY: READ_BYTES,
}


class RoleReady(BoundaryModel):
    version: Literal["1"]
    root: WorkspaceRootProof


class ReadAction(BoundaryModel):
    path: Name


def _utf8(value: str) -> bytes:
    if len(value) > FILE_BYTES or "\0" in value:
        raise ValueError("invalid file text")
    encoded = value.encode("utf-8")
    if len(encoded) > FILE_BYTES:
        raise ValueError("invalid file text")
    return encoded


def normalize_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


class Replacement(BoundaryModel):
    oldText: Annotated[StrictStr, Field(min_length=1, max_length=FILE_BYTES)]
    newText: Annotated[StrictStr, Field(max_length=FILE_BYTES)]


class EditAction(BoundaryModel):
    kind: Literal["edit"] = "edit"
    path: Name
    edits: Annotated[
        tuple[Replacement, ...], Field(min_length=1, max_length=MAX_REPLACEMENTS)
    ]

    @field_validator("edits", mode="before")
    @classmethod
    def _ordered_replacements(cls, value: object) -> object:
        if type(value) not in (list, tuple):
            raise ValueError("invalid edit replacements")
        ordered = cast("list[object] | tuple[object, ...]", value)
        if not 1 <= len(ordered) <= MAX_REPLACEMENTS:
            raise ValueError("invalid edit replacements")
        return ordered

    @field_validator("edits")
    @classmethod
    def _canonical(cls, edits: tuple[Replacement, ...]) -> tuple[Replacement, ...]:
        total = sum(
            len(_utf8(edit.oldText)) + len(_utf8(edit.newText)) for edit in edits
        )
        if total > FILE_BYTES:
            raise ValueError("invalid edit size")
        return tuple(
            Replacement(
                oldText=normalize_lines(edit.oldText),
                newText=normalize_lines(edit.newText),
            )
            for edit in edits
        )


class WriteAction(BoundaryModel):
    kind: Literal["write"] = "write"
    path: Name
    content: Annotated[StrictStr, Field(max_length=FILE_BYTES)]

    @field_validator("content")
    @classmethod
    def _bounded_text(cls, text: str) -> str:
        _utf8(text)
        return text


MutationAction = Annotated[EditAction | WriteAction, Field(discriminator="kind")]
FileAction = ReadAction | MutationAction


class Correlation(BoundaryModel):
    operation: OperationId
    generation: Generation
    nonce: OperationId


class Prepare(BoundaryModel):
    call: Correlation
    ready: RoleReady
    action: FileAction
    cutoff: Uint64


class TargetReady(BoundaryModel):
    kind: Literal["prepared"] = "prepared"
    target: WorkspaceTargetProof | MutationTargetProof


class Refused(BoundaryModel):
    kind: Literal["refused"] = "refused"
    code: RefusalCode


class Prepared(BoundaryModel):
    call: Correlation
    action: Digest
    outcome: Annotated[TargetReady | Refused, Field(discriminator="kind")]


class Commit(BoundaryModel):
    call: Correlation
    prepared: Digest
    challenge: OperationId


class ReadSize(BoundaryModel):
    kind: Literal["read"] = "read"
    size: Annotated[StrictInt, Field(ge=0, le=READ_BYTES)]


class MutationSize(BoundaryModel):
    kind: Literal["written"] = "written"
    size: Annotated[StrictInt, Field(ge=0, le=FILE_BYTES)]


class EditRefused(BoundaryModel):
    kind: Literal["edit_refused"] = "edit_refused"


MutationTerminal = MutationSize | Refused | EditRefused


class Done(BoundaryModel):
    commit: Commit
    outcome: Annotated[ReadSize | MutationTerminal, Field(discriminator="kind")]


def digest(payload: bytes) -> str:
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def record_bytes(record: BoundaryModel) -> bytes:
    return record.model_dump_json().encode("utf-8")


async def receive(
    channel: BoundedChannel,
    cutoff: int,
    frame: Frame,
    model: type[Record],
    *,
    received: Callable[[], None] | None = None,
) -> tuple[Record, bytes]:
    _, payload = await channel.read_typed_frame(
        cutoff, {frame: LIMITS[frame]}, received=received
    )
    value = decode_strict_json(payload, LIMITS[frame], 6)
    if isinstance(value, JsonRefusal):
        raise ChannelError(ChannelFailure.MALFORMED)
    try:
        return model.model_validate(value), payload
    except ValidationError:
        raise ChannelError(ChannelFailure.MALFORMED) from None


async def send(
    channel: BoundedChannel,
    cutoff: int,
    frame: Frame,
    record: BoundaryModel,
    *,
    guard: SendGuard | None = None,
    sent: Callable[[], None] | None = None,
) -> str:
    payload = record_bytes(record)
    if len(payload) > LIMITS[frame]:
        raise ChannelError(ChannelFailure.CAPACITY)
    await channel.write_typed_frame(frame, payload, cutoff, guard=guard, sent=sent)
    return digest(payload)
