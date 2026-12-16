import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from kora.api.exchange import COMPONENT
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    refusal,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.engine.authorization import NamespaceOperation
from kora.models.errors import ApiErrorCode, ReadProjectionDetails
from kora.models.run_result import RESULT_BYTES, RunResult
from kora.observability import CATALOG, EventSpec, FieldKind, Level

FINISHED = CATALOG.register(
    EventSpec(
        "api.run_result.finished",
        COMPONENT,
        Level.DEBUG,
        "saved run result read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


class RunResultUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RunResultRoute:
    database: Database
    reader: Callable[[str, str], Awaitable[RunResult | None]]

    async def __call__(self, ns: str, run: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.read, ns, run, request)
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
                    connection, ns, run, NamespaceOperation.RESULT
                )
            if isinstance(target, Response):
                return target, 0
            scoped.set()
            if request.scope.get("query_string") or (body.done() and not body.result()):
                return refusal(ApiErrorCode.VALIDATION), 0
            async with asyncio.timeout_at(deadline):
                result = await self.reader(*target)
            if result is None:
                return refusal(ApiErrorCode.NOT_FOUND), 0
            if result.run_id != run:
                return refusal(ApiErrorCode.INTERNAL), 0
            checked = RunResult.model_validate(result.model_dump())
            content = checked.model_dump_json().encode()
            if len(content) > RESULT_BYTES:
                details = ReadProjectionDetails(
                    reason="read_projection_too_large", run_id=run
                )
                return refusal(ApiErrorCode.CONFLICT, details), 0
        except TimeoutError:
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except RunResultUnavailable:
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except ValidationError:
            return refusal(ApiErrorCode.INTERNAL), 0
        return Response(
            content,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        ), 1
