import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from kora.api.console_routes import ConsoleRoutes
from kora.api.console_sessions import BrowserIdentity, ConsoleSession, ConsoleSessions
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import BodyRejected, read_json_body
from kora.api.responses import error_response
from kora.api.routes import CONSOLE_ROUTES, RouteName
from kora.api.run_event_route import refusal
from kora.db.connection import (
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.namespace_reads import granted_namespace_id
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.transactions import writer_transaction
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.engine.bound_approval import (
    CANDIDATE_MOVED_CODE,
    MISSING_REF_CODE,
    UNREACHABLE_CODE,
    BoundApprovalConflict,
    BoundApprovalInvalid,
    BoundApprovalResolution,
    HeadReader,
    is_commit_sha,
    list_bound_approvals,
    read_bound_approval,
    resolve_bound_approval,
    snapshot_bound_approval,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.models.errors import ApiError, ApiErrorEnvelope, EmptyDetails
from kora.models.errors import ApiErrorCode as Code
from kora.models.inbox import BoundInboxPage, BoundInboxReceipt, BoundInboxReview
from kora.protocols.authentication import Principal
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.inbox import BoundApprovalFilter, BoundInboxAnswer
from kora.protocols.time import Clock

VALID_STATUS_FILTERS: frozenset[str] = frozenset(
    {"pending", "approved", "rejected", "expired", "invalidated", "all"}
)
MAX_REQUEST_BYTES: int = 16_384
MAX_RESPONSE_BYTES: int = 2 * 1024 * 1024


def _stale_response(
    status: str | None = None,
    reason: str | None = None,
) -> Response:
    if reason == CANDIDATE_MOVED_CODE:
        message = "The candidate head moved; approval was invalidated."
    elif reason == MISSING_REF_CODE:
        message = "The bound reference is missing; approval was invalidated."
    elif status == "invalidated":
        message = "This bound approval has been invalidated."
    elif status == "expired":
        message = "This approval request has expired."
    elif status in ("approved", "rejected"):
        message = "This approval request has already been answered."
    else:
        message = "The bound approval revision or state no longer matches."
    error = ApiError(
        code=Code.APPROVAL_STALE,
        message=message,
        retryable=False,
        details=EmptyDetails(),
        request_id=current_exchange().request_id,
    )
    return error_response(ApiErrorEnvelope(error=error), method="POST")


def _json_response(
    model: BoundInboxPage | BoundInboxReview | BoundInboxReceipt,
) -> Response:
    data = model.model_dump_json().encode("utf-8")
    if len(data) > MAX_RESPONSE_BYTES:
        return refusal(Code.CONFLICT)
    return Response(
        data, media_type="application/json", headers={"Cache-Control": "no-store"}
    )


def _parse_list_query(
    request: Request,
) -> tuple[str | None, BoundApprovalFilter] | None:
    raw = request.scope.get("query_string", b"")
    if len(raw) > 128:
        return None
    if not raw:
        return None, "pending"
    params = request.query_params
    if any(key not in ("cursor", "status") for key in params):
        return None
    if len(params.getlist("cursor")) > 1 or len(params.getlist("status")) > 1:
        return None
    cursor = params.get("cursor")
    if cursor is not None and not is_identifier(cursor):
        return None
    status_value = params.get("status", "pending")
    if status_value == "pending":
        return cursor, "pending"
    if status_value == "approved":
        return cursor, "approved"
    if status_value == "rejected":
        return cursor, "rejected"
    if status_value == "expired":
        return cursor, "expired"
    if status_value == "invalidated":
        return cursor, "invalidated"
    if status_value == "all":
        return cursor, "all"
    return None


@dataclass(frozen=True, slots=True, repr=False)
class _Session:
    sessions: ConsoleSessions
    key: str
    original: ConsoleSession

    def current(self) -> bool:
        return self.sessions.current(self.key) is self.original


async def _browser_session(
    console: ConsoleRoutes, request: Request
) -> _Session | Response:
    if not console.same_origin(request) or "authorization" in request.headers:
        return refusal(Code.FORBIDDEN)
    active = (
        console.mutation_session(request)
        if request.method == "POST"
        else console.session(request)
    )
    if isinstance(active, Response):
        return active
    if active is None:
        return refusal(Code.UNAUTHENTICATED)
    access = await console.authorize_session(request)
    if isinstance(access, Response):
        return access
    if access[0] is not active[1]:
        return refusal(Code.UNAUTHENTICATED)
    if not access[1].team_grants:
        return refusal(Code.FORBIDDEN)
    return _Session(console.sessions, *active)


@dataclass(frozen=True, slots=True)
class BoundInboxRoutes:
    """HTTP handlers for commit-bound approval listing, review, and responses."""

    database: Database
    clock: Clock
    identifiers: IdentifierGenerator
    limits: ClaimPollLimits
    vcs: HeadReader | None = None
    vcs_context: Callable[[], ProtocolContext] | None = None

    def register(self, app: FastAPI, console: ConsoleRoutes | None = None) -> None:
        """Register bearer routes and optional team browser adapters."""

        async def page(ns: str, request: Request) -> Response:
            return await self.dispatch(request, ns, None, console)

        async def detail(ns: str, item: str, request: Request) -> Response:
            return await self.dispatch(request, ns, item, console)

        for route_name, browser, handler, method, operation_id, model in (
            (
                RouteName.BOUND_INBOX,
                RouteName.CONSOLE_BOUND_INBOX,
                page,
                "GET",
                "list_bound_inbox",
                BoundInboxPage,
            ),
            (
                RouteName.BOUND_REVIEW,
                RouteName.CONSOLE_BOUND_REVIEW,
                detail,
                "GET",
                "review_bound_inbox",
                BoundInboxReview,
            ),
            (
                RouteName.BOUND_ANSWER,
                RouteName.CONSOLE_BOUND_ANSWER,
                detail,
                "POST",
                "answer_bound_inbox",
                BoundInboxReceipt,
            ),
        ):
            extra: dict[str, object] | None = None
            if method == "POST":
                extra = {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": BoundInboxAnswer.model_json_schema()
                            }
                        },
                    }
                }
            elif route_name is RouteName.BOUND_INBOX:
                extra = {
                    "parameters": [
                        {
                            "name": "cursor",
                            "in": "query",
                            "schema": {"type": "string", "maxLength": 26},
                        },
                        {
                            "name": "status",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": sorted(VALID_STATUS_FILTERS),
                            },
                        },
                    ]
                }
            app.add_api_route(
                route_name.value,
                handler,
                methods=[method],
                operation_id=operation_id,
                response_model=model,
                openapi_extra=extra,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 422, 503)
                },
            )

            if console is not None and (
                method == "GET"
                or (self.vcs is not None and self.vcs_context is not None)
            ):
                app.add_api_route(
                    browser.value, handler, methods=[method], include_in_schema=False
                )

    async def dispatch(
        self, request: Request, ns: str, item: str | None, console: ConsoleRoutes | None
    ) -> Response:
        try:
            async with asyncio.timeout(10):
                session = None
                if console is not None and current_exchange().route in CONSOLE_ROUTES:
                    session = await _browser_session(console, request)
                    if isinstance(session, Response):
                        return session
                response = await self.handle(request, ns, item, session)
                if session is not None and not session.current():
                    return refusal(Code.UNAUTHENTICATED)
                return response
        except BodyRejected:
            return refusal(Code.VALIDATION)
        except BoundApprovalInvalid:
            return refusal(Code.VALIDATION)
        except (BoundApprovalConflict, ValidationError):
            return _stale_response()
        except (TeamAuthorityInvalid, GraphAccountRejected):
            return refusal(Code.FORBIDDEN)
        except (
            ClientDisconnect,
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            SQLAlchemyError,
            LockError,
            TimeoutError,
        ):
            return refusal(Code.UNAVAILABLE)

    async def handle(
        self, request: Request, ns: str, item: str | None, session: _Session | None
    ) -> Response:
        principal = current_exchange().principal
        if principal is None or principal.kind != "user":
            return refusal(Code.FORBIDDEN)
        approvable = set(
            authorized_namespace_ids(principal, NamespaceOperation.APPROVE)
        )
        readable = set(authorized_namespace_ids(principal, NamespaceOperation.RESULT))
        allowed = tuple(sorted(approvable & readable))
        if not allowed:
            return refusal(Code.FORBIDDEN)
        post = request.method == "POST"
        cursor: str | None = None
        status_filter: BoundApprovalFilter = "pending"
        if item is None:
            parsed_query = _parse_list_query(request)
            if parsed_query is None:
                return refusal(Code.VALIDATION)
            cursor, status_filter = parsed_query
        else:
            if request.scope.get("query_string", b"") or not is_identifier(item):
                return refusal(Code.VALIDATION)
        answer: BoundInboxAnswer | None = None
        if post:
            if request.headers.getlist("content-type") != ["application/json"]:
                return refusal(Code.VALIDATION)
            answer = await read_json_body(request, BoundInboxAnswer, MAX_REQUEST_BYTES)
        else:
            async for chunk in request.stream():
                if chunk:
                    return refusal(Code.VALIDATION)
        if session is not None and not session.current():
            return refusal(Code.UNAUTHENTICATED)
        direct = session is not None and isinstance(
            session.original.credential, BrowserIdentity
        )
        token_id = None if direct else principal.token_id
        async with self.database.read_snapshot() as reader:
            namespace_id = await granted_namespace_id(reader, ns, allowed)
            if namespace_id is None:
                return refusal(Code.FORBIDDEN)
            if not (
                permits(principal, namespace_id, NamespaceOperation.APPROVE)
                and permits(principal, namespace_id, NamespaceOperation.RESULT)
            ):
                return refusal(Code.FORBIDDEN)
            expiry = None
            if principal.team_grants:
                expiry = await TeamDirectory().reviewer_expiry(
                    reader,
                    principal.owner,
                    namespace_id,
                    token_id,
                    lock=False,
                )
                if expiry is None or expiry <= self.clock.now():
                    return refusal(Code.FORBIDDEN)
            if item is None:
                records, next_cursor = await list_bound_approvals(
                    reader, namespace_id, cursor=cursor, status=status_filter
                )
                if principal.team_grants:
                    accounts = GraphAccounts()
                    runs = dict.fromkeys(
                        (record.scope.graph_id, record.run_id) for record in records
                    )
                    for graph_id, run_id in runs:
                        await accounts.require_current(
                            reader, namespace_id, graph_id, run_id
                        )
                if expiry is not None and expiry <= self.clock.now():
                    return refusal(Code.FORBIDDEN)
                return _json_response(
                    BoundInboxPage(
                        items=tuple(record.item for record in records),
                        next_cursor=next_cursor,
                    )
                )
            record = await read_bound_approval(reader, namespace_id, item)
            if record is None:
                return refusal(Code.NOT_FOUND)
            if not post:
                if principal.team_grants:
                    await GraphAccounts().require_current(
                        reader, namespace_id, record.scope.graph_id, record.run_id
                    )
                if expiry is not None and expiry <= self.clock.now():
                    return refusal(Code.FORBIDDEN)
                return _json_response(
                    BoundInboxReview(
                        item=record.item,
                        revision=record.revision,
                        cost=record.cost,
                    )
                )
        if answer is None:
            return refusal(Code.VALIDATION)
        return await self._respond(
            principal, namespace_id, item, answer, session, token_id
        )

    async def _respond(
        self,
        principal: Principal,
        namespace_id: str,
        approval_id: str,
        answer: BoundInboxAnswer,
        session: _Session | None,
        token_id: str | None,
    ) -> Response:
        snapshot, early = await snapshot_bound_approval(
            self.database, namespace_id, approval_id, answer.revision, self.clock.now
        )
        if session is not None and not session.current():
            return refusal(Code.UNAUTHENTICATED)
        if early is not None:
            return _stale_response(early.approval_status, early.reason)
        if snapshot is None:
            return _stale_response()
        observed_head: str | None = None
        vcs_error: str | None = None
        expired_now = (
            snapshot.wake_at is not None and self.clock.now() >= snapshot.wake_at
        )
        if session is not None and not expired_now and snapshot.target_ref is None:
            return _stale_response()
        if (
            not expired_now
            and snapshot.target_ref is not None
            and self.vcs is not None
            and self.vcs_context is not None
        ):
            try:
                observed_head = await self.vcs.head_sha(
                    snapshot.target_ref, self.vcs_context()
                )
            except KoraProtocolError as error:
                if error.code == MISSING_REF_CODE:
                    vcs_error = MISSING_REF_CODE
                elif error.code == UNREACHABLE_CODE:
                    return refusal(Code.UNAVAILABLE)
                else:
                    return refusal(Code.UNAVAILABLE)
            if vcs_error is None and not is_commit_sha(observed_head):
                return refusal(Code.UNAVAILABLE)
        if session is not None and not session.current():
            return refusal(Code.UNAUTHENTICATED)
        async with self.database.transaction() as writer:
            locks = TransitionLocks(writer)
            await locks.acquire_run(snapshot.run_id)
            expires = None
            if principal.team_grants:
                expires = await TeamDirectory().reviewer_expiry(
                    writer, principal.owner, namespace_id, token_id, lock=True
                )
                if expires is None:
                    return refusal(Code.FORBIDDEN)
                await GraphAccounts().guard_claim(
                    writer, namespace_id, snapshot.scope.graph_id, snapshot.run_id
                )

            def active() -> bool:
                return (expires is None or self.clock.now() < expires) and (
                    session is None or session.current()
                )

            context = ExpiryContext(
                writer,
                locks,
                snapshot.scope,
                snapshot.run_id,
                self.clock.now,
                self.identifiers,
                self.limits.expiry,
                self.limits.snapshot.sources.attempt_row,
            )
            await locks.acquire_scopes(context.capacity_scopes(None))
            if not active():
                return refusal(Code.FORBIDDEN)
            resolution = await resolve_bound_approval(
                context,
                approval_id,
                reply=(principal, answer, active),
                observed_head_sha=observed_head,
                vcs_error=vcs_error,
                expected_target_ref=snapshot.target_ref,
            )

            def before_commit() -> None:
                if not active():
                    raise TeamAuthorityInvalid()
                if (
                    resolution.status in ("approved", "rejected")
                    and snapshot.wake_at is not None
                    and self.clock.now() >= snapshot.wake_at
                ):
                    raise BoundApprovalConflict("bound approval expired")

            writer_transaction(writer).before_commit(before_commit)
        return self._receipt_or_stale(resolution, answer)

    @staticmethod
    def _receipt_or_stale(
        resolution: BoundApprovalResolution,
        answer: BoundInboxAnswer,
    ) -> Response:
        if (
            resolution.status in ("approved", "rejected")
            and resolution.bound_commit_sha is not None
        ):
            decision_status = resolution.status
            node_status: Literal["succeeded", "failed"] = (
                "succeeded" if resolution.status == "approved" else "failed"
            )
            return _json_response(
                BoundInboxReceipt(
                    id=resolution.approval_id,
                    decision=answer.decision,
                    status=decision_status,
                    node_status=node_status,
                    bound_commit_sha=resolution.bound_commit_sha,
                    observed_head_sha=resolution.observed_head_sha,
                )
            )
        return _stale_response(resolution.approval_status, resolution.reason)
