import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from kora.api.console_routes import ConsoleRoutes
from kora.api.console_sessions import BrowserIdentity, ConsoleSession
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import BodyRejected, read_json_body
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_event_route import refusal
from kora.api.run_result_route import RunResultUnavailable
from kora.db.connection import DatabaseSnapshotRejected, DatabaseWriterRejected
from kora.db.cost_reads import CostReadRefused
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.namespace_reads import granted_namespace_id
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.transactions import writer_transaction
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.inbox import (
    Pending,
    StaleReview,
    pending,
    request_status,
    resolve_review,
)
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.run_settlement import RunSettlementFailed
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.models.errors import ApiError, ApiErrorEnvelope, EmptyDetails
from kora.models.errors import ApiErrorCode as Code
from kora.models.inbox import InboxPage, InboxReceipt, InboxReview
from kora.models.run_result import RunResult
from kora.protocols.authentication import Principal
from kora.protocols.inbox import InboxAnswer, InboxItem

Session = tuple[str, ConsoleSession]


def conflict(status: str | None = None) -> Response:
    if status == "expired":
        message = "This question has expired."
    elif status in ("approved", "rejected"):
        message = "This question has already been answered."
    else:
        message = "The reviewed result or evidence no longer matches."
    error = ApiError(
        code=Code.APPROVAL_STALE,
        message=message,
        retryable=False,
        details=EmptyDetails(),
        request_id=current_exchange().request_id,
    )
    return error_response(ApiErrorEnvelope(error=error), method="POST")


def content(model: InboxPage | InboxReview | InboxReceipt) -> Response:
    data = model.model_dump_json().encode()
    if len(data) > 2 * 1024 * 1024:
        return refusal(Code.CONFLICT)
    return Response(
        data, media_type="application/json", headers={"Cache-Control": "no-store"}
    )


@dataclass(frozen=True, slots=True)
class InboxRoutes:
    console: ConsoleRoutes
    namespace_id: str
    reader: Callable[[str, InboxItem], Awaitable[RunResult | None]]
    identifiers: IdentifierGenerator
    limits: ClaimPollLimits

    def register(self, app: FastAPI) -> None:
        async def page(ns: str, request: Request) -> Response:
            return await self.dispatch(request, ns, None)

        async def review(ns: str, item: str, request: Request) -> Response:
            return await self.dispatch(request, ns, item)

        for public, browser, handler, method, name, model in (
            (
                RouteName.INBOX,
                RouteName.CONSOLE_INBOX,
                page,
                "GET",
                "list_inbox",
                InboxPage,
            ),
            (
                RouteName.REVIEW,
                RouteName.CONSOLE_REVIEW,
                review,
                "GET",
                "review_inbox",
                InboxReview,
            ),
            (
                RouteName.ANSWER,
                RouteName.CONSOLE_ANSWER,
                review,
                "POST",
                "answer_inbox",
                InboxReceipt,
            ),
        ):
            extra = None
            if method == "POST":
                extra = {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": InboxAnswer.model_json_schema()
                            }
                        },
                    }
                }
            elif public is RouteName.INBOX:
                extra = {
                    "parameters": [
                        {
                            "name": "cursor",
                            "in": "query",
                            "schema": {"type": "string", "maxLength": 26},
                        }
                    ]
                }
            app.add_api_route(
                public.value,
                handler,
                methods=[method],
                operation_id=name,
                response_model=model,
                openapi_extra=extra,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 422, 503)
                },
            )
            app.add_api_route(
                browser.value, handler, methods=[method], include_in_schema=False
            )

    async def dispatch(self, request: Request, ns: str, item: str | None) -> Response:
        try:
            async with asyncio.timeout(10):
                return await self.handle(request, ns, item)
        except BodyRejected:
            return refusal(Code.VALIDATION)
        except (StaleReview, RunResultUnavailable, CostReadRefused, ValidationError):
            return conflict()
        except (TeamAuthorityInvalid, GraphAccountRejected):
            return refusal(Code.FORBIDDEN)
        except (
            ClientDisconnect,
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            SQLAlchemyError,
            LockError,
            RunSettlementFailed,
            TimeoutError,
        ):
            return refusal(Code.UNAVAILABLE)

    async def handle(self, request: Request, ns: str, item: str | None) -> Response:
        session = None
        post = request.method == "POST"
        if current_exchange().route in (
            RouteName.CONSOLE_INBOX,
            RouteName.CONSOLE_REVIEW,
            RouteName.CONSOLE_ANSWER,
        ):
            if (
                not self.console.same_origin(request)
                or "authorization" in request.headers
            ):
                return refusal(Code.FORBIDDEN)
            active = (
                self.console.mutation_session(request)
                if post
                else self.console.session(request)
            )
            if isinstance(active, Response):
                return active
            access = await self.console.authorize_session(request)
            if isinstance(access, Response):
                return access
            if active is None or active[1] is not access[0]:
                return refusal(Code.UNAUTHENTICATED)
            session = active
        principal = current_exchange().principal
        namespace = self.namespace_id
        if (
            principal is None
            or not principal.team_grants
            or not all(
                permits(principal, namespace, op)
                for op in (NamespaceOperation.RESULT, NamespaceOperation.APPROVE)
            )
        ):
            return refusal(Code.FORBIDDEN)
        raw = request.scope.get("query_string", b"")
        if len(raw) > 64 or (item is not None and (raw or not is_identifier(item))):
            return refusal(Code.VALIDATION)
        cursor = request.query_params.get("cursor")
        if raw and (
            cursor is None
            or not is_identifier(cursor)
            or raw != ("cursor=" + cursor).encode()
        ):
            return refusal(Code.VALIDATION)
        answer = None
        if post:
            if request.headers.getlist("content-type") != ["application/json"]:
                return refusal(Code.VALIDATION)
            answer = await read_json_body(request, InboxAnswer, 16384)
        else:
            async for chunk in request.stream():
                if chunk:
                    return refusal(Code.VALIDATION)
        clock = self.console.sessions.clock
        browser = session and isinstance(session[1].credential, BrowserIdentity)
        token_id = None if browser else principal.token_id
        async with self.console.database.read_snapshot() as reader:
            if not await granted_namespace_id(reader, ns, (namespace,)):
                return refusal(Code.FORBIDDEN)
            expiry = await TeamDirectory().reviewer_expiry(
                reader, principal.owner, namespace, token_id, lock=False
            )
            if expiry is None or expiry <= clock.now():
                return refusal(Code.FORBIDDEN)
            if session and self.console.sessions.current(session[0]) is not session[1]:
                return refusal(Code.UNAUTHENTICATED)
            rows = await pending(reader, namespace, request_id=item, after=cursor)
            if item is None:
                if expiry <= clock.now():
                    return refusal(Code.FORBIDDEN)
                if (
                    session
                    and self.console.sessions.current(session[0]) is not session[1]
                ):
                    return refusal(Code.UNAUTHENTICATED)
                return content(
                    InboxPage(
                        items=tuple(
                            r.item for r in rows[:25] if r.item.deadline > clock.now()
                        ),
                        next_cursor=rows[24].item.id if len(rows) > 25 else None,
                    )
                )
            if len(rows) != 1:
                return conflict(await request_status(reader, namespace, item))
            review = rows[0]
            if answer is not None and answer.revision != review.item.revision():
                return conflict()
            cost = await review.verify(reader)
        if clock.now() >= review.item.deadline:
            return await self.apply(principal, session, review, None)
        result = await self.reader(namespace, review.item)
        if result is None or result.graph_version_id != review.item.graph_version_id:
            raise StaleReview()
        if session and self.console.sessions.current(session[0]) is not session[1]:
            return refusal(Code.UNAUTHENTICATED)
        if answer is None:
            async with self.console.database.read_snapshot() as reader:
                expiry = await TeamDirectory().reviewer_expiry(
                    reader,
                    principal.owner,
                    namespace,
                    token_id,
                    lock=False,
                )
                if expiry is None or expiry <= clock.now():
                    return refusal(Code.FORBIDDEN)
                current = await pending(reader, namespace, request_id=item)
                if current != [review] or review.item.deadline <= clock.now():
                    return refusal(Code.APPROVAL_STALE)
                facts = await review.verified_quote(reader)
                if expiry <= clock.now():
                    return refusal(Code.FORBIDDEN)
                if review.item.deadline <= clock.now():
                    return refusal(Code.APPROVAL_STALE)
                if (
                    session
                    and self.console.sessions.current(session[0]) is not session[1]
                ):
                    return refusal(Code.UNAUTHENTICATED)
            return content(
                InboxReview(
                    item=review.item,
                    revision=review.item.revision(),
                    result=result,
                    evidence=facts,
                    cost=cost,
                )
            )
        return await self.apply(principal, session, review, answer)

    async def apply(
        self,
        principal: Principal,
        session: Session | None,
        review: Pending,
        answer: InboxAnswer | None,
    ) -> Response:
        clock = self.console.sessions.clock
        browser = session and isinstance(session[1].credential, BrowserIdentity)
        async with self.console.database.transaction() as writer:
            locks = TransitionLocks(writer)
            await locks.acquire_run(review.run_id)
            expires = await TeamDirectory().reviewer_expiry(
                writer,
                principal.owner,
                self.namespace_id,
                None if browser else principal.token_id,
                lock=True,
            )
            if expires is None:
                return refusal(Code.FORBIDDEN)

            def active() -> bool:
                return clock.now() < expires and (
                    session is None
                    or self.console.sessions.current(session[0]) is session[1]
                )

            context = ExpiryContext(
                writer,
                locks,
                review.scope,
                review.run_id,
                clock.now,
                self.identifiers,
                self.limits.expiry,
                self.limits.snapshot.sources.attempt_row,
            )
            if answer is not None:
                await GraphAccounts().guard_claim(
                    writer, self.namespace_id, review.scope.graph_id, review.run_id
                )
            await locks.acquire_scopes(context.capacity_scopes(None))
            if not active():
                return refusal(Code.FORBIDDEN)
            status = await resolve_review(
                context, reply=None if answer is None else (principal, answer, active)
            )
            if status is None:
                return conflict(
                    await request_status(writer, self.namespace_id, review.item.id)
                )
            if status in ("approved", "rejected"):

                def before_commit() -> None:
                    if not active():
                        raise TeamAuthorityInvalid()
                    if clock.now() >= review.item.deadline:
                        raise StaleReview()

                writer_transaction(writer).before_commit(before_commit)
        if status not in ("approved", "rejected") or answer is None:
            return conflict(status)
        return content(
            InboxReceipt(
                id=review.item.id,
                decision=answer.decision,
                run_status="succeeded" if status == "approved" else "failed",
            )
        )
