import asyncio
import base64
import re
from dataclasses import dataclass
from functools import partial
from typing import Literal
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import Response

from kora.api.exchange import COMPONENT
from kora.api.run_event_query import RAW_QUERY_BYTES, CanonicalId
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    refusal,
)
from kora.db.action_status import (
    ActionRecord,
    PublicationRecord,
    read_actions,
    read_personal_publications,
    read_publications,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.engine.authorization import NamespaceOperation
from kora.engine.bound_approval import DraftActionObservation
from kora.engine.custom_publishers import PublicationState
from kora.models.action_status import (
    ActionsQuery,
    DryRunAction,
    ExternalActionItem,
    ExternalActionPage,
    PublicationAction,
    action_key,
)
from kora.models.errors import ApiErrorCode, ReadProjectionDetails, WireRecord
from kora.models.run_events import DEFAULT_LIMIT, PAGE_BYTES, EventLimit
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.publisher import RepositoryTarget
from kora.protocols.time import Clock

FINISHED = CATALOG.register(
    EventSpec(
        "api.run_actions.finished",
        COMPONENT,
        Level.DEBUG,
        "external action read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


class ActionPosition(WireRecord):
    version: Literal[1] = 1
    operation: Literal["run_actions"] = "run_actions"
    namespace: CanonicalId
    run: CanonicalId
    limit: EventLimit
    after: CanonicalId

    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


def page_selector(
    raw: bytes, namespace: str, run: str
) -> tuple[int, str | None, str | None]:
    if len(raw) > RAW_QUERY_BYTES:
        raise ValueError("query too large")
    pairs = parse_qsl(
        raw.decode("ascii"),
        keep_blank_values=True,
        strict_parsing=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=2,
    )
    values = dict(pairs)
    limit = values.get("limit", str(DEFAULT_LIMIT))
    if (
        len(values) != len(pairs)
        or values.keys() - ActionsQuery.model_fields.keys()
        or re.fullmatch(r"[1-9][0-9]{0,2}", limit) is None
    ):
        raise ValueError("invalid action query")
    query = ActionsQuery(
        limit=int(limit), cursor=values.get("cursor"), lookup=values.get("lookup")
    )
    if query.lookup and len(pairs) != 1:
        raise ValueError("lookup cannot be paged")
    cursor = query.cursor
    if cursor is None:
        return query.limit, None, query.lookup
    data = base64.b64decode(
        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
    )
    position = ActionPosition.model_validate_json(data)
    if (
        position.namespace != namespace
        or position.run != run
        or position.limit != query.limit
        or position.encode() != cursor
    ):
        raise ValueError("invalid action cursor")
    return query.limit, position.after, None


def action_item(record: ActionRecord) -> ExternalActionItem:
    action = None
    if record.draft_action is not None:
        action = DraftActionObservation.model_validate_json(record.draft_action)
        if (
            action.approval_id != record.approval_id
            or action.bound_commit_sha != record.bound_commit_sha
        ):
            raise ValueError("draft observation does not match its approval")
    return ExternalActionItem(
        approval_id=record.approval_id,
        node_instance_id="node_" + record.node_id,
        step=record.step,
        bound_commit_sha=record.bound_commit_sha,
        action_kind="draft_change_request",
        observed_head_sha=record.observed_head_sha
        if action is None
        else action.observed_head_sha,
        status="pending_dispatch" if action is None else action.status,
        confirmed_draft=None
        if action is None or action.status == "unknown"
        else action.status != "refused",
        external_id=None if action is None else action.external_id,
        number=None if action is None else action.number,
        url=None if action is None else action.url,
        reason=None if action is None else action.reason,
        error_class=None if action is None else action.error_class,
        observed_at=record.approved_at if action is None else action.observed_at,
    )


def publication_item(
    record: PublicationRecord, namespace_id: str, run_id: str
) -> PublicationAction | DryRunAction:
    if record.personal and not record.simulated:
        receipt = PublicationAction.model_validate_json(record.observation)
        if (
            not receipt.personal_direct
            or receipt.node_instance_id != "node_" + record.node_id
            or receipt.step != record.step
        ):
            raise ValueError("foreign personal action")
        return receipt
    if record.simulated:
        action = DryRunAction.model_validate_json(record.observation)
        if (
            action.run_id != "run_" + run_id
            or action.node_instance_id != "node_" + record.node_id
            or action.step != record.step
        ):
            raise ValueError("foreign dry run")
        return action
    state = PublicationState.model_validate_json(record.observation)
    intent, reply = state.intent, state.reply
    if (
        intent.grant.namespace_id != namespace_id
        or intent.run_id != run_id
        or intent.node_id != record.node_id
        or intent.grant.step != record.step
    ):
        raise ValueError("foreign publication")
    success = reply.status in ("created", "observed")
    return PublicationAction(
        action_kind=intent.target.kind,
        destination=intent.target.name,
        approval_id=intent.approval_id,
        node_instance_id="node_" + record.node_id,
        step=record.step,
        bound_commit_sha=intent.commit,
        observed_head_sha=reply.head_sha if success else None,
        artifact_digest=intent.artifact_digest,
        intent_digest=state.intent_digest,
        status="reconciled"
        if reply.status == "observed"
        else "unknown"
        if reply.status == "published"
        else reply.status,
        confirmed_draft=True if success and intent.commit is not None else None,
        external_id=intent.target.repository_id
        if success and isinstance(intent.target, RepositoryTarget)
        else None,
        number=reply.number,
        url=reply.url,
        observed_at=state.observed_at,
    )


@dataclass(frozen=True, slots=True)
class RunActionsRoute:
    database: Database
    clock: Clock

    async def __call__(self, ns: str, run: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.read, ns, run, request), max_body=0
        )

    async def read(
        self,
        ns: str,
        run: str,
        request: Request,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        try:
            async with self.database.read_snapshot(deadline=deadline) as connection:
                target = await authorized_run(
                    connection, ns, run, NamespaceOperation.READ
                )
                if isinstance(target, Response):
                    return target, 0
                scoped.set()
                if body.done() and not body.result():
                    return refusal(ApiErrorCode.VALIDATION), 0
                try:
                    limit, after, lookup = page_selector(
                        request.scope.get("query_string", b""), *target
                    )
                except ValueError:
                    return refusal(ApiErrorCode.VALIDATION), 0
                at = self.clock.now()
                records = (
                    ()
                    if lookup
                    else await read_actions(connection, *target, after, limit)
                )
                personal = await read_personal_publications(
                    connection, *target, after, limit, lookup
                )
                publications = await read_publications(
                    connection, *target, after, limit, lookup
                )
            combined: list[ExternalActionItem | PublicationAction | DryRunAction] = [
                action_item(row) for row in records[:limit]
            ]
            combined.extend(
                publication_item(row, *target) for row in publications[:limit]
            )
            combined.extend(publication_item(row, *target) for row in personal[:limit])
            items = tuple(sorted(combined, key=action_key)[:limit])
            cursor = None
            if len(records) + len(publications) + len(personal) > limit:
                cursor = ActionPosition(
                    namespace=target[0],
                    run=target[1],
                    limit=limit,
                    after=action_key(items[-1]),
                ).encode()
            page = ExternalActionPage(
                run_id=run, items=items, observed_at=at, next_cursor=cursor
            )
            content = page.model_dump_json().encode()
            if len(content) > PAGE_BYTES:
                details = ReadProjectionDetails(
                    reason="read_projection_too_large", run_id=run
                )
                return refusal(ApiErrorCode.CONFLICT, details), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except ValueError:
            return refusal(ApiErrorCode.INTERNAL), 0
        return Response(
            content,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        ), len(items)
