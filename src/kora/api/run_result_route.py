import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from kora.api.exchange import COMPONENT, current_exchange
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    event_reason,
    refusal,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.run_event_reads import read_result_status, read_terminal_event
from kora.engine.authorization import NamespaceOperation, permits
from kora.ir.node import ErrorClass
from kora.models.errors import (
    ApiErrorCode,
    ReadProjectionDetails,
    ResultConflictDetails,
)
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


class ResultIdentityMismatch(Exception):
    pass


class ResultTooLarge(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RunResultRoute:
    database: Database
    reader: Callable[[str, str], Awaitable[RunResult | None]]
    step_reader: Callable[[str, str, str], Awaitable[RunResult | None]] | None = None

    async def verified(
        self,
        namespace_id: str,
        run_id: str,
        *,
        version_id: str | None = None,
        step: str | None = None,
    ) -> tuple[RunResult, bytes] | None:
        result = (
            await self.step_reader(namespace_id, run_id, step)
            if step and self.step_reader
            else await self.reader(namespace_id, run_id)
        )
        if result is None:
            return None
        if (
            (step and result.node_path != step)
            or result.run_id != "run_" + run_id
            or (version_id is not None and result.graph_version_id != version_id)
        ):
            raise ResultIdentityMismatch()
        checked = RunResult.model_validate(result.model_dump())
        content = checked.model_dump_json().encode()
        if len(content) > RESULT_BYTES:
            raise ResultTooLarge()
        return checked, content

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
                    connection,
                    ns,
                    run,
                    NamespaceOperation.READ,
                    denied=ApiErrorCode.NOT_FOUND,
                )
                if isinstance(target, Response):
                    return target, 0
                status = await read_result_status(connection, *target)
                failure = None
                if status in ("failed", "cancelled"):
                    fields = await read_terminal_event(connection, *target, status)
                    if fields is not None:
                        failure = (
                            ErrorClass.CANCELLED
                            if status == "cancelled"
                            else event_reason(fields)
                        )
            scoped.set()
            if request.scope.get("query_string") or (body.done() and not body.result()):
                return refusal(ApiErrorCode.VALIDATION), 0
            if status != "succeeded":
                if status not in ("pending", "running", "failed", "cancelled"):
                    return refusal(ApiErrorCode.INTERNAL), 0
                conflict = ResultConflictDetails(
                    reason="run_failed"
                    if status == "failed"
                    else "run_cancelled"
                    if status == "cancelled"
                    else "run_in_progress",
                    next_action="check_runs_or_events",
                    failure_reason=failure,
                )
                return refusal(ApiErrorCode.CONFLICT, conflict), 0
            principal = current_exchange().principal
            if principal is None or not permits(
                principal, target[0], NamespaceOperation.RESULT
            ):
                return refusal(ApiErrorCode.FORBIDDEN), 0
            async with asyncio.timeout_at(deadline):
                if not await body:
                    return refusal(ApiErrorCode.VALIDATION), 0
                result = await self.verified(*target)
            if result is None:
                return refusal(ApiErrorCode.NOT_FOUND), 0
            _, content = result
        except ResultTooLarge:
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
        except (ResultIdentityMismatch, ValidationError):
            return refusal(ApiErrorCode.INTERNAL), 0
        return Response(
            content,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        ), 1
