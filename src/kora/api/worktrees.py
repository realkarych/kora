import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.authentication import authenticate_route
from kora.api.errors import RequestRejection, definitive_error
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import BodyRejected, decode_json_body, read_bytes
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.db.connection import Database
from kora.db.tables import (
    approval_request,
    attempt,
    attempt_patch,
    node_instance,
    run,
    run_repository_revision,
    run_review,
    wait,
)
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.worktrees import PruneRequest, PruneResponse
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock

Cleanup = Callable[[str, str, str, str, str | None, bool], Awaitable[bool]]


class WorktreePruner:
    def __init__(self, database: Database, clock: Clock, cleanup: Cleanup) -> None:
        self.database = database
        self.clock = clock
        self.cleanup = cleanup
        self.lock = asyncio.Lock()

    async def prune(self, options: PruneRequest) -> PruneResponse:
        now = self.clock.now()
        before = now - timedelta(seconds=options.older_than_seconds)
        nodes = node_instance.alias()
        other_attempt = attempt.alias()
        run_nodes = select(nodes.c.id).where(nodes.c.run_id == run.c.id).correlate(run)
        revision = run_repository_revision
        terminal = ("succeeded", "failed", "cancelled")
        query = (
            select(
                attempt.c.id,
                revision.c.repo,
                revision.c.requested_ref,
                revision.c.resolved_rev,
                attempt_patch.c.sha256,
            )
            .select_from(
                run.join(revision, revision.c.run_id == run.c.id)
                .join(node_instance, node_instance.c.run_id == run.c.id)
                .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
                .outerjoin(attempt_patch, attempt_patch.c.attempt_id == attempt.c.id)
            )
            .where(
                run.c.status.in_(terminal),
                run.c.finished_at <= before,
                attempt.c.status.in_(terminal),
                attempt.c.recovery_required.is_(False),
                attempt.c.finished_at <= before,
                ~select(nodes.c.id)
                .where(
                    nodes.c.run_id == run.c.id,
                    nodes.c.status.not_in((*terminal, "skipped", "upstream_failed")),
                )
                .exists(),
                ~select(other_attempt.c.id)
                .where(
                    other_attempt.c.node_instance_id.in_(run_nodes),
                    other_attempt.c.status.not_in(terminal)
                    | other_attempt.c.recovery_required.is_(True),
                )
                .exists(),
                ~select(wait.c.id)
                .where(wait.c.node_instance_id.in_(run_nodes), wait.c.status == "open")
                .exists(),
                ~select(approval_request.c.id)
                .where(
                    approval_request.c.node_instance_id.in_(run_nodes),
                    approval_request.c.status == "pending",
                )
                .exists(),
                ~select(run_review.c.run_id)
                .where(
                    run_review.c.run_id == run.c.id,
                    run_review.c.document.is_(None),
                    run_review.c.expires_at.is_(None) | (run_review.c.expires_at > now),
                )
                .exists(),
            )
            .order_by(attempt.c.id, revision.c.repo)
            .limit(128)
        )
        count = 0
        async with self.lock:
            page = query
            while True:
                async with self.database.read_transaction() as reader:
                    rows = (await reader.execute(page)).all()
                if not rows:
                    break
                for identity, repo, ref, sha, digest in rows:
                    if await self.cleanup(
                        repo, ref, sha, identity, digest, options.dry_run
                    ):
                        count += 1
                last, name = rows[-1][:2]
                page = query.where(
                    (attempt.c.id > last)
                    | ((attempt.c.id == last) & (revision.c.repo > name))
                )
        return PruneResponse(dry_run=options.dry_run, worktrees=count)

    def register(self, app: FastAPI, authenticator: Authenticator) -> None:
        async def handle(request: Request) -> Response:
            exchange = current_exchange()
            principal = exchange.principal
            forbidden = definitive_error(
                ApiErrorCode.FORBIDDEN, request_id=exchange.request_id
            )
            if principal is None or not principal.platform:
                return error_response(forbidden, method=request.method)
            try:
                if request.scope["query_string"]:
                    raise BodyRejected(RequestRejection.SELECTORS)
                body = await read_bytes(request, 1024)
                try:
                    options = PruneRequest.model_validate(
                        decode_json_body(body) if body else {}
                    )
                except ValidationError:
                    raise BodyRejected(RequestRejection.FRAMEWORK_SHAPE) from None
            except BodyRejected as rejection:
                return error_response(
                    rejection.envelope(exchange.request_id), method=request.method
                )
            current = await authenticate_route(
                request, authenticator, self.clock, "user", current_authority=True
            )
            if isinstance(current, ApiErrorEnvelope):
                return error_response(current, method=request.method)
            if (
                not current.platform
                or current.owner != principal.owner
                or current.token_id != principal.token_id
            ):
                return error_response(forbidden, method=request.method)
            result = await self.prune(options)
            return JSONResponse(result.model_dump(mode="json"))

        app.add_api_route(
            RouteName.PRUNE_WORKTREES.value,
            handle,
            methods=["POST"],
            response_model=PruneResponse,
            openapi_extra={
                "requestBody": {
                    "content": {
                        "application/json": {"schema": PruneRequest.model_json_schema()}
                    }
                }
            },
        )
