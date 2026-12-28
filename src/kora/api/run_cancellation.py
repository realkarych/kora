import asyncio
import re
from dataclasses import dataclass

from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request
from starlette.responses import Response

from kora.api.console_routes import ConsoleRoutes
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import BodyRejected, read_bytes, read_json_body
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_event_route import refusal
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import (
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.identifiers import IdentifierGenerator
from kora.db.team_authentication import TeamAuthorityInvalid
from kora.engine.agent_completion import AgentCompletionRefused
from kora.engine.dependency_settlement import DependencySettlementFailed
from kora.engine.expiry_context import ExpiryFailed
from kora.engine.locks import LockError
from kora.engine.personal_recovery import ObserveExit, observe_interruption
from kora.engine.run_cancellation import RunCancellation, RunMissing, StaleCancellation
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.models.errors import ApiError, ApiErrorEnvelope, EmptyDetails
from kora.models.errors import ApiErrorCode as Code
from kora.models.run_cancellation import (
    PAGE_SIZE,
    CancellationCursor,
    CancellationPreview,
    CancellationReceipt,
    CancelRunRequest,
    ResolutionReceipt,
    ResolveRunRequest,
    SignalReceipt,
    SignalRequest,
)
from kora.models.run_events import ULID_PATTERN
from kora.protocols.time import Clock

CURSOR = TypeAdapter(CancellationCursor)


def _stale_message(stale: StaleCancellation) -> str:
    route = current_exchange().route
    if stale.terminal:
        return "The run has finished and can no longer be cancelled."
    if route in (RouteName.RESOLVE_RUN, RouteName.CONSOLE_RESOLVE_RUN):
        if stale.revision_changed:
            return (
                "The revision does not match the current run. "
                "Review events and get a fresh cancellation preview."
            )
        return (
            "Resolution requires an interrupted Personal attempt with "
            "attempt.recovery_required and confirmed process exit."
        )
    if route in (RouteName.SIGNAL_RUN, RouteName.CONSOLE_SIGNAL_RUN):
        return "Check the waiting node, event, payload and deadline."
    return "Preview the run again before cancelling."


@dataclass(frozen=True, slots=True)
class RunCancellationRoutes:
    database: Database
    identifiers: IdentifierGenerator
    limits: ClaimPollLimits
    personal_codex: bool = False
    local_team: bool = False
    personal_exit: ObserveExit | None = None

    def register(
        self, app: FastAPI, clock: Clock, console: ConsoleRoutes | None
    ) -> None:
        if console is not None and (
            console.database is not self.database or console.sessions.clock is not clock
        ):
            raise ValueError(
                "Cancellation and console must share a database and clock."
            )

        async def dispatch(ns: str, run: str, request: Request) -> Response:
            try:
                async with asyncio.timeout(10):
                    return await self.handle(request, ns, run, clock, console)
            except BodyRejected:
                return refusal(Code.VALIDATION)
            except TeamAuthorityInvalid:
                return refusal(Code.FORBIDDEN)
            except RunMissing:
                return refusal(Code.NOT_FOUND)
            except StaleCancellation as stale:
                error = ApiError(
                    code=Code.APPROVAL_STALE,
                    message=_stale_message(stale),
                    retryable=False,
                    details=EmptyDetails(),
                    request_id=current_exchange().request_id,
                )
                return error_response(
                    ApiErrorEnvelope(error=error), method=request.method
                )
            except (
                ValidationError,
                AgentCompletionRefused,
                ClaimSourcesRejected,
                DatabaseSnapshotRejected,
                DatabaseWriterRejected,
                DependencySettlementFailed,
                SQLAlchemyError,
                LockError,
                ExpiryFailed,
                TimeoutError,
            ):
                return refusal(Code.UNAVAILABLE)

        for public, browser, method, operation, model, extra in (
            (
                RouteName.CANCEL_PREVIEW,
                RouteName.CONSOLE_CANCEL_PREVIEW,
                "GET",
                "preview_run_cancellation",
                CancellationPreview,
                {
                    "parameters": [
                        {
                            "name": "cursor",
                            "in": "query",
                            "schema": CURSOR.json_schema(),
                        }
                    ]
                },
            ),
            (
                RouteName.SIGNAL_RUN,
                RouteName.CONSOLE_SIGNAL_RUN,
                "POST",
                "signal_run",
                SignalReceipt,
                {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": SignalRequest.model_json_schema()
                            }
                        },
                    }
                },
            ),
            (
                RouteName.RESOLVE_RUN,
                RouteName.CONSOLE_RESOLVE_RUN,
                "POST",
                "resolve_run",
                ResolutionReceipt,
                {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": ResolveRunRequest.model_json_schema()
                            }
                        },
                    }
                },
            ),
            (
                RouteName.CANCEL_RUN,
                RouteName.CONSOLE_CANCEL_RUN,
                "POST",
                "cancel_run",
                CancellationReceipt,
                {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": CancelRunRequest.model_json_schema()
                            }
                        },
                    }
                },
            ),
        ):
            app.add_api_route(
                public.value,
                dispatch,
                methods=[method],
                operation_id=operation,
                response_model=model,
                openapi_extra=extra,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 422, 503)
                },
            )
            if console is not None:
                app.add_api_route(
                    browser.value, dispatch, methods=[method], include_in_schema=False
                )

    async def handle(
        self,
        request: Request,
        ns: str,
        run: str,
        clock: Clock,
        console: ConsoleRoutes | None,
    ) -> Response:
        active = None
        browser = False
        if current_exchange().route in (
            RouteName.CONSOLE_CANCEL_PREVIEW,
            RouteName.CONSOLE_CANCEL_RUN,
            RouteName.CONSOLE_RESOLVE_RUN,
            RouteName.CONSOLE_SIGNAL_RUN,
        ):
            if console is None:
                return refusal(Code.FORBIDDEN)
            session = await console.operation_session(request)
            if isinstance(session, Response):
                return session
            active, browser = session
        principal = current_exchange().principal
        if principal is None:
            return refusal(Code.UNAUTHENTICATED)
        if not re.fullmatch(f"run_{ULID_PATTERN}", run):
            return refusal(Code.VALIDATION)
        action = RunCancellation(
            principal,
            ns,
            run[4:],
            clock.now,
            self.identifiers,
            self.limits,
            active,
            browser,
            self.personal_codex,
            self.local_team,
        )
        raw = request.scope.get("query_string", b"")
        if request.method == "POST" and (
            raw or request.headers.getlist("content-type") != ["application/json"]
        ):
            return refusal(Code.VALIDATION)
        if request.method == "POST" and current_exchange().route in (
            RouteName.SIGNAL_RUN,
            RouteName.CONSOLE_SIGNAL_RUN,
        ):
            signal = await read_json_body(request, SignalRequest, 18432)
            async with self.database.transaction() as writer:
                identity = await action.signal(
                    writer, signal.node, signal.event, dict(signal.payload)
                )
            response = SignalReceipt(
                run_id=run, node=signal.node, event=signal.event, wait_id=identity
            )
        elif request.method == "POST":
            body = (
                await read_json_body(request, ResolveRunRequest, 16384)
                if current_exchange().route
                in (RouteName.RESOLVE_RUN, RouteName.CONSOLE_RESOLVE_RUN)
                else await read_json_body(request, CancelRunRequest, 16384)
            )
            proof = None
            if self.personal_exit is not None:
                async with self.database.read_snapshot() as reader:
                    subject = await action.interruption(reader)
                if subject is not None:
                    proof = await observe_interruption(subject, self.personal_exit)
            if isinstance(body, ResolveRunRequest):
                async with self.database.transaction() as writer:
                    original, replacement = await action.resolve(
                        writer,
                        body.revision,
                        body.decision,
                        body.attempt_id[4:] if body.attempt_id else None,
                        proof,
                    )
                response = ResolutionReceipt(
                    run_id=run,
                    attempt_id="att_" + original,
                    decision=body.decision,
                    next_attempt_id="att_" + replacement if replacement else None,
                )
            else:
                async with self.database.transaction() as writer:
                    outstanding = await action.apply(
                        writer, body.revision, body.reason, proof=proof
                    )
                response = CancellationReceipt(
                    run_id=run,
                    status="cancellation_requested" if outstanding else "cancelled",
                    outstanding_attempts=outstanding,
                )
        else:
            await read_bytes(request, 0)
            cursor = None
            offset = 0
            if raw:
                if len(raw) > 96 or not raw.isascii() or not raw.startswith(b"cursor="):
                    return refusal(Code.VALIDATION)
                try:
                    cursor = CURSOR.validate_python(raw[7:].decode("ascii"))
                except ValidationError:
                    return refusal(Code.VALIDATION)
                offset = int(cursor.split(".")[1])
                if offset % PAGE_SIZE:
                    return refusal(Code.VALIDATION)
            async with self.database.read_snapshot() as reader:
                impact = await action.preview(reader, offset, PAGE_SIZE)
            total = impact.nodes + impact.attempts
            if cursor and cursor != f"{impact.revision}.{offset}":
                raise StaleCancellation(terminal=impact.terminal)
            if offset and offset >= total:
                return refusal(Code.VALIDATION)
            end = offset + PAGE_SIZE
            response = CancellationPreview.model_validate(
                {
                    "run_id": run,
                    "run_status": impact.status,
                    "cancellable": impact.cancellable,
                    "revision": impact.revision,
                    "affected_nodes": impact.nodes,
                    "affected_attempts": impact.attempts,
                    "outstanding_attempts": impact.outstanding,
                    "offset": offset,
                    "node_ids": tuple("node_" + key for key in impact.node_ids),
                    "attempt_ids": tuple("att_" + key for key in impact.attempt_ids),
                    "next_cursor": f"{impact.revision}.{end}" if end < total else None,
                }
            )
        if active is not None and not active():
            return refusal(Code.UNAUTHENTICATED)
        return Response(response.model_dump_json(), media_type="application/json")
