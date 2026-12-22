import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Literal

from pydantic import TypeAdapter, ValidationError
from starlette.requests import Request
from starlette.responses import Response

from kora.api.exchange import COMPONENT, current_exchange
from kora.api.run_event_query import (
    INVALID_CURSOR,
    CanonicalId,
    InvalidPageParameter,
    page_parameters,
)
from kora.api.run_event_route import (
    READ_BUDGET,
    bounded_run_read,
    page_refusal,
    refusal,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.namespace_reads import granted_namespace_id
from kora.db.run_event_page_v1 import ACTOR_BYTES
from kora.db.run_list import InvalidRunVersion, RunListRecord, read_run_page
from kora.engine.authorization import NamespaceOperation, authorized_namespace_ids
from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.errors import ApiErrorCode, WireRecord
from kora.models.run_events import CURSOR_BYTES, TokenEventActor
from kora.models.run_list import (
    RUN_LIST_BYTES,
    RunInitiator,
    RunListFilters,
    RunListPage,
    RunListQuery,
    RunSummaryItem,
    TargetKey,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.identity import Instant
from kora.protocols.time import Clock

TARGET = TypeAdapter(TargetKey | None)
TIMESTAMP = "a UTC RFC 3339 timestamp such as 2026-11-05T00:00:00Z"
FILTER_ISSUES: dict[tuple[str | int, ...], ParameterIssue] = {
    ("graph",): ParameterIssue(
        "graph",
        ParameterRule.INVALID_ID,
        "1-64 lowercase ASCII letters, digits or underscores, starting with a letter",
    ),
    ("target",): ParameterIssue(
        "target",
        ParameterRule.INVALID_ID,
        "a target key up to 256 characters, such as repo:orders/123",
    ),
    ("status",): ParameterIssue(
        "status", ParameterRule.ENUM, "pending, running, succeeded, failed or cancelled"
    ),
    ("since",): ParameterIssue("since", ParameterRule.INVALID_TIMESTAMP, TIMESTAMP),
    ("until",): ParameterIssue("until", ParameterRule.INVALID_TIMESTAMP, TIMESTAMP),
    (): ParameterIssue("until", ParameterRule.INVALID_INTERVAL, "since < until"),
}
FINISHED = CATALOG.register(
    EventSpec(
        "api.run_list.finished",
        COMPONENT,
        Level.DEBUG,
        "namespace run read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


class RunListPosition(WireRecord):
    operation: Literal["runs"] = "runs"
    version: Literal[1] = 1
    order: Literal["created_at_id_desc"] = "created_at_id_desc"
    namespace: CanonicalId
    filters: RunListFilters
    created_at: Instant
    run_id: CanonicalId

    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


def page_selector(
    raw: bytes, namespace: str
) -> tuple[RunListFilters, tuple[datetime, str] | None]:
    values = page_parameters(raw, 3 * (CURSOR_BYTES + 512), events=False)
    try:
        query = RunListQuery.from_parameters(values)
    except ValidationError as error:
        location = error.errors(include_input=False, include_context=False)[0]["loc"]
        if issue := FILTER_ISSUES.get(location):
            raise InvalidPageParameter(issue) from None
        raise
    filters = RunListFilters.model_validate(query.model_dump(exclude={"cursor"}))
    cursor = query.cursor
    if cursor is None:
        return filters, None
    try:
        data = base64.b64decode(
            cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
        )
        position = RunListPosition.model_validate_json(data)
    except ValueError:
        raise InvalidPageParameter(INVALID_CURSOR) from None
    if (
        position.namespace != namespace
        or position.filters != filters
        or position.encode() != cursor
    ):
        raise InvalidPageParameter(INVALID_CURSOR)
    return filters, (position.created_at, position.run_id)


def _initiator(raw: str | None) -> RunInitiator | None:
    if raw is None:
        return None
    try:
        actor = TokenEventActor.model_validate(
            decode_strict_json(raw.encode(), ACTOR_BYTES, 1)
        )
    except ValidationError:
        return None
    return RunInitiator(kind=actor.kind, owner=actor.owner)


def _summary(record: RunListRecord) -> RunSummaryItem:
    try:
        target = TARGET.validate_python(record.target_key)
    except ValidationError:
        target = None
    return RunSummaryItem.model_validate(
        {
            "run_id": f"run_{record.run_id}",
            "graph": record.graph,
            "graph_version_id": f"gv_{record.version_id}",
            "status": record.status,
            "target_key": target,
            "initiator": _initiator(record.actor),
            "graph_account_id": record.account_id,
            "graph_account_revision": record.revision,
            "created_at": record.created_at,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
        }
    )


@dataclass(frozen=True, slots=True)
class RunListRoute:
    database: Database
    clock: Clock

    async def __call__(self, ns: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.page, ns, request), max_body=0
        )

    async def page(
        self,
        ns: str,
        request: Request,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        principal = current_exchange().principal
        if principal is None:
            raise RuntimeError("An authenticated user is required.")
        try:
            async with self.database.read_snapshot(deadline=deadline) as connection:
                namespace = await granted_namespace_id(
                    connection,
                    ns,
                    authorized_namespace_ids(principal, NamespaceOperation.READ),
                )
                if namespace is None:
                    return refusal(ApiErrorCode.FORBIDDEN), 0
                scoped.set()
                if body.done() and not body.result():
                    return refusal(ApiErrorCode.VALIDATION), 0
                try:
                    query, after = page_selector(
                        request.scope.get("query_string", b""), namespace
                    )
                except InvalidPageParameter as error:
                    return page_refusal(error.issue), 0
                except ValueError:
                    return refusal(ApiErrorCode.VALIDATION), 0
                observed_at = self.clock.now()
                records = await read_run_page(
                    connection,
                    namespace,
                    graph_name=query.graph,
                    target=query.target,
                    status=query.status,
                    since=query.start,
                    until=query.end,
                    after=after,
                    limit=query.limit,
                )
            cursor = None
            if len(records) > query.limit:
                last = records[query.limit - 1]
                cursor = RunListPosition(
                    namespace=namespace,
                    filters=query,
                    created_at=last.created_at,
                    run_id=last.run_id,
                ).encode()
            page = RunListPage(
                items=tuple(_summary(record) for record in records[: query.limit]),
                observed_at=observed_at,
                next_cursor=cursor,
            )
            content = page.model_dump_json().encode()
            if len(content) > RUN_LIST_BYTES:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except (InvalidRunVersion, ValidationError):
            return refusal(ApiErrorCode.INTERNAL), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        return Response(content, media_type="application/json"), len(page.items)
