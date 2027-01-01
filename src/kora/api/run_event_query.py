import base64
import re
from typing import Annotated, Literal
from urllib.parse import parse_qsl, unquote_plus

from pydantic import Field, StrictStr

from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.models.errors import WireRecord
from kora.models.run_events import (
    CURSOR_BYTES,
    CURSOR_PATTERN,
    ULID_PATTERN,
    EventLimit,
    RunEventsQuery,
)
from kora.models.run_list import RunListQuery

CanonicalId = Annotated[StrictStr, Field(pattern=f"^{ULID_PATTERN}$")]
RAW_QUERY_BYTES: int = 3 * (CURSOR_BYTES + len("limit=100&cursor=&follow=false"))


class RunEventPosition(WireRecord):
    version: Literal[1] = 1
    operation: Literal["run_events"] = "run_events"
    order: Literal["id_desc"] = "id_desc"
    namespace: CanonicalId
    run: CanonicalId
    limit: EventLimit
    ceiling: CanonicalId
    after: CanonicalId

    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


INVALID_CURSOR = ParameterIssue(
    "cursor", ParameterRule.INVALID_CURSOR, "cursor from the same query"
)
INVALID_LIMIT = ParameterIssue(
    "limit", ParameterRule.INVALID_LIMIT, "integer from 1 to 100"
)
UNSUPPORTED_FOLLOW = ParameterIssue(
    "follow", ParameterRule.UNSUPPORTED_OPTION, "omit follow"
)


class InvalidPageParameter(ValueError):
    def __init__(self, issue: ParameterIssue) -> None:
        super().__init__(issue.rule.value)
        self.issue = issue


def page_parameters(raw: bytes, max_bytes: int, *, events: bool) -> dict[str, str]:
    if len(raw) > max_bytes:
        raise ValueError("invalid run page selector")
    fields = RunEventsQuery.model_fields if events else RunListQuery.model_fields
    query = raw.decode("ascii")
    if not events:
        seen: set[str] = set()
        for pair in query.split("&", len(fields)):
            key = unquote_plus(pair.partition("=")[0], errors="strict")
            if key in seen and key in fields:
                raise InvalidPageParameter(
                    ParameterIssue(
                        key, ParameterRule.UNSUPPORTED_OPTION, "supply only once"
                    )
                )
            seen.add(key)
    pairs = parse_qsl(
        query,
        keep_blank_values=True,
        strict_parsing=True,
        encoding="ascii" if events else "utf-8",
        errors="surrogateescape",
        max_num_fields=len(fields),
    )
    values = dict(pairs)
    undecodable = {
        key for key, value in pairs if re.search(r"[\udc80-\udcff]", key + value)
    }
    if undecodable and (
        len(values) != len(pairs)
        or values.keys() - fields.keys() - {"follow"}
        or undecodable - {"cursor", "limit", "follow"}
    ):
        raise ValueError("invalid run page selector")
    if "follow" in values and (not events or values["follow"] != "false"):
        raise InvalidPageParameter(UNSUPPORTED_FOLLOW)
    if len(values) != len(pairs):
        raise ValueError("invalid run page selector")
    limit = values.get("limit")
    if limit is not None and (
        not re.fullmatch(r"[1-9][0-9]{0,2}", limit) or int(limit) > 100
    ):
        raise InvalidPageParameter(INVALID_LIMIT)
    cursor = values.get("cursor")
    if cursor is not None and (
        len(cursor) > CURSOR_BYTES or not re.fullmatch(CURSOR_PATTERN, cursor)
    ):
        raise InvalidPageParameter(INVALID_CURSOR)
    return values


def parse_event_query(raw: bytes) -> RunEventsQuery:
    values = page_parameters(raw, RAW_QUERY_BYTES, events=True)
    if values.keys() - RunEventsQuery.model_fields.keys():
        raise ValueError("invalid run event page selector")
    return RunEventsQuery(
        limit=int(values.get("limit", "100")), cursor=values.get("cursor")
    )


def decode_event_position(
    query: RunEventsQuery, namespace: str, run: str
) -> RunEventPosition | None:
    cursor = query.cursor
    if cursor is None:
        return None
    try:
        data = base64.b64decode(
            cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
        )
        position = RunEventPosition.model_validate_json(data)
    except ValueError:
        raise InvalidPageParameter(INVALID_CURSOR) from None
    if (
        position.namespace != namespace
        or position.run != run
        or position.limit != query.limit
        or position.after > position.ceiling
        or position.encode() != cursor
    ):
        raise InvalidPageParameter(INVALID_CURSOR)
    return position
