import re
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictStr

from kora.models.errors import WireRecord
from kora.models.run_events import DEFAULT_LIMIT, EventCursor, RunIdentity
from kora.protocols.identity import Identifier, Instant

LOGIN_LINK_PATH = "/api/v1/auth/login-links"
REDEEM_PATH = "/api/v1/auth/session/{code}"
CODE_PATTERN = r"[0-9a-f]{64}"
NamespaceName = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


def is_loopback_http_origin(origin: str) -> bool:
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", origin)
    return match is not None and int(match[1]) <= 65535


class LoginSelection(WireRecord):
    namespace: NamespaceName
    run_id: RunIdentity


class SessionSelection(WireRecord):
    destination: Literal["session"]


LoginTarget = LoginSelection | SessionSelection


class LoginLinkReceipt(WireRecord):
    url: StrictStr


class SessionNamespace(WireRecord):
    name: NamespaceName
    transcripts: StrictBool


class CurrentSessionPage(WireRecord):
    owner: Identifier
    approve: StrictBool
    platform: StrictBool
    items: tuple[SessionNamespace, ...] = Field(max_length=DEFAULT_LIMIT)
    next_cursor: EventCursor | None
    observed_at: Instant
