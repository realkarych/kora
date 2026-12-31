import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta

from fastapi import FastAPI
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.authentication import authenticate_route
from kora.api.errors import RequestRejection, definitive_error
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import BodyRejected, decode_json_body, read_bytes
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.db.connection import Database
from kora.db.run_revisions import prunable_worktree_attempts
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
        count = 0
        after: tuple[str, str] | None = None
        async with self.lock:
            while True:
                async with self.database.read_transaction() as reader:
                    rows = await prunable_worktree_attempts(
                        reader, before=before, now=now, after=after
                    )
                if not rows:
                    break
                for identity, repo, ref, sha, digest in rows:
                    if await self.cleanup(
                        repo, ref, sha, identity, digest, options.dry_run
                    ):
                        count += 1
                after = (rows[-1][0], rows[-1][1])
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
