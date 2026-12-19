from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
)
from pydantic_core import PydanticCustomError

from kora.models.errors import WireRecord
from kora.models.launchable_graphs import GraphName
from kora.protocols.identity_records import Identifier

SubjectText = Annotated[
    str,
    StringConstraints(
        strict=True, min_length=1, max_length=255, pattern=r"^[\x01-\x7f]+$"
    ),
]
IssuerUrl = Annotated[
    str,
    StringConstraints(
        strict=True, min_length=9, max_length=2048, pattern=r"^https://[\x21-\x7e]+$"
    ),
]


def _validate_issuer(value: str) -> str:
    if any(char in value for char in "?#\\"):
        raise PydanticCustomError("invalid_issuer", "Issuer URL is invalid.")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise PydanticCustomError("invalid_issuer", "Issuer URL is invalid.") from None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or parsed.netloc.endswith(":")
    ):
        raise PydanticCustomError("invalid_issuer", "Issuer URL is invalid.")
    return value


class MembershipFlags(WireRecord):
    viewer: StrictBool
    operator: StrictBool
    editor: StrictBool
    admin: StrictBool
    transcripts: StrictBool
    approve: StrictBool


class MemberRecord(MembershipFlags):
    owner_id: Identifier
    enabled: StrictBool


class MemberList(WireRecord):
    members: tuple[MemberRecord, ...]


class MembershipRemoved(WireRecord):
    namespace: GraphName
    owner_id: Identifier
    removed: Literal[True]


class GraphAccountState(WireRecord):
    graph: GraphName
    configured: StrictBool
    enabled: StrictBool | None
    revision: Annotated[StrictInt, Field(ge=1, le=2**31 - 1)] | None


class GraphAccountUpdate(WireRecord):
    enabled: StrictBool


class IdentityAllowlistEntry(WireRecord):
    issuer: IssuerUrl = Field(repr=False)
    subject: SubjectText = Field(repr=False)

    @field_validator("issuer")
    @classmethod
    def check_issuer(cls, value: str) -> str:
        return _validate_issuer(value)


class IdentityCreate(IdentityAllowlistEntry):
    enabled: StrictBool = True


class IdentityUpdate(WireRecord):
    enabled: StrictBool


class IdentityRecord(WireRecord):
    owner_id: Identifier
    enabled: StrictBool


class TokenRevoked(WireRecord):
    revoked: Literal[True]


class AdminMembersCommand(WireRecord):
    action: Literal["list", "set", "remove"]
    namespace: GraphName
    owner_id: Identifier | None = None
    viewer: StrictBool | None = None
    operator: StrictBool | None = None
    editor: StrictBool | None = None
    admin: StrictBool | None = None
    transcripts: StrictBool | None = None
    approve: StrictBool | None = None


class AdminAccountCommand(WireRecord):
    action: Literal["show", "set"]
    namespace: GraphName
    graph: GraphName
    enabled: StrictBool | None = None


class AdminIdentitiesCommand(WireRecord):
    action: Literal["create", "set"]
    owner_id: Identifier | None = None
    issuer: IssuerUrl | None = Field(default=None, repr=False)
    subject: SubjectText | None = Field(default=None, repr=False)
    enabled: StrictBool | None = None

    @field_validator("issuer")
    @classmethod
    def check_issuer(cls, value: str | None) -> str | None:
        return None if value is None else _validate_issuer(value)


class AdminTokensCommand(WireRecord):
    action: Literal["revoke"]
    token_id: Identifier
