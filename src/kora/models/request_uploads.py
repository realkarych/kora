from typing import Annotated, Final, Literal

from pydantic import Field, StrictBool, StrictInt, TypeAdapter

from kora.ir.scalars import Digest
from kora.models.errors import WireRecord
from kora.protocols.identity import Count, Identifier
from kora.protocols.storage_models import MAX_PARTS, PayloadSize

REQUEST_UPLOAD_PART_BYTES: Final[int] = 16_777_216
REQUEST_UPLOAD_META_BYTES: Final[int] = 16_384

PartIndex = Annotated[StrictInt, Field(ge=0, lt=MAX_PARTS)]
PartSize = Annotated[StrictInt, Field(ge=0, le=REQUEST_UPLOAD_PART_BYTES)]


class RequestUploadGrant(WireRecord):
    lease_epoch: Count
    dispatcher_id: Identifier
    payload_kind: Literal["execution_request"]


class RequestUploadDeclaration(WireRecord):
    upload_ref: Identifier
    total_size: PayloadSize
    payload_digest: Digest


class RequestUploadPart(RequestUploadDeclaration):
    index: PartIndex
    final: StrictBool


class RequestUploadData(RequestUploadGrant):
    mode: Literal["data"]
    digest: Digest
    size: PartSize
    part: RequestUploadPart


class RequestUploadRecover(RequestUploadGrant, RequestUploadDeclaration):
    mode: Literal["recover"]


RequestUploadRequest = Annotated[
    RequestUploadData | RequestUploadRecover, Field(discriminator="mode")
]
REQUEST_UPLOAD_REQUEST = TypeAdapter(RequestUploadRequest)
