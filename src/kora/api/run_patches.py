import asyncio
import re
from base64 import b64encode
from dataclasses import dataclass
from functools import partial
from urllib.parse import parse_qsl

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response

from kora.api.console_routes import ConsoleRoutes, console_error
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.routes import RouteName
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    refresh_result_access,
    refusal,
)
from kora.db.attempt_patches import PatchRecord, read_patch_chunk, read_patches
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.retention_reads import read_payload_retentions
from kora.engine.authorization import NamespaceOperation, permits
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.run_patches import (
    PATCH_PAGE_BYTES,
    PatchChunk,
    PatchSummary,
    RunPatches,
    RunPatchesQuery,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock

FINISHED = CATALOG.register(
    EventSpec(
        "api.run_patches.finished",
        COMPONENT,
        Level.DEBUG,
        "run patch read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


def _query(raw: bytes) -> RunPatchesQuery:
    if not raw:
        return RunPatchesQuery()
    if len(raw) > 256:
        raise ValueError()
    pairs = parse_qsl(
        raw.decode("ascii"),
        strict_parsing=True,
        keep_blank_values=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=2,
    )
    fields = dict(pairs)
    if fields.keys() != {"attempt_id", "offset"} or not re.fullmatch(
        r"0|[1-9][0-9]{0,6}", fields["offset"]
    ):
        raise ValueError()
    return RunPatchesQuery(
        attempt_id=fields["attempt_id"], offset=int(fields["offset"])
    )


def _summary(record: PatchRecord, expired: bool, access: bool) -> PatchSummary:
    if not record.stored:
        state = "worker_only"
    elif expired:
        state = "expired"
    elif not access:
        state = "restricted"
    elif not record.present:
        raise ValueError("Stored patch unavailable.")
    else:
        state = "available"
    return PatchSummary(
        attempt_id="att_" + record.attempt_id,
        node_path=record.node_path,
        base_rev=record.base_rev,
        size_bytes=record.size_bytes,
        sha256=record.sha256,
        empty=record.size_bytes == 0,
        availability=state,
    )


@dataclass(frozen=True, slots=True)
class RunPatchesRoute:
    database: Database

    def register(
        self,
        framework: FastAPI,
        authenticator: Authenticator,
        clock: Clock,
        console: ConsoleRoutes,
    ) -> None:
        async def patches(ns: str, run: str, request: Request) -> Response:
            read = partial(self.read, request, authenticator, clock, ns, run)
            return await bounded_run_read(request, FINISHED, read, max_body=0)

        properties = RunPatchesQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.RUN_PATCHES.value,
            patches,
            methods=["GET"],
            operation_id="list_run_patches",
            response_model=RunPatches,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {"name": name, "in": "query", "schema": properties[name]}
                    for name in RunPatchesQuery.model_fields
                ]
            },
        )

        async def browser(ns: str, run: str, request: Request) -> Response:
            if not console.prepare_read(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            return await patches(ns, run, request)

        framework.add_api_route(
            RouteName.CONSOLE_RUN_PATCHES.value,
            browser,
            methods=["GET"],
            include_in_schema=False,
        )

    async def read(
        self,
        request: Request,
        authenticator: Authenticator,
        clock: Clock,
        ns: str,
        run: str,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        try:
            query = _query(request.scope.get("query_string", b""))
        except ValueError:
            return refusal(ApiErrorCode.VALIDATION), 0
        principal = current_exchange().principal
        if principal is None:
            return refusal(ApiErrorCode.UNAUTHENTICATED), 0
        attempt = query.attempt_id[4:] if query.attempt_id else None
        offset = query.offset
        try:
            async with asyncio.timeout_at(deadline):
                async with self.database.read_snapshot(deadline=deadline) as reader:
                    target = await authorized_run(
                        reader,
                        ns,
                        run,
                        NamespaceOperation.READ,
                        denied=ApiErrorCode.NOT_FOUND,
                    )
                    if isinstance(target, Response):
                        return target, 0
                    namespace, run_id = target
                    scoped.set()
                    if body.done() and not body.result():
                        return refusal(ApiErrorCode.VALIDATION), 0
                    access = permits(principal, namespace, NamespaceOperation.RESULT)
                    records = await read_patches(reader, namespace, run_id, attempt)
                    policies = await read_payload_retentions(
                        reader,
                        namespace,
                        {run_id},
                        require_version=any(row.stored for row in records),
                    )
                    policy = policies.get(run_id)
                    expired = policy is not None and policy.result_expired(clock.now())
                    items = tuple(_summary(row, expired, access) for row in records)
                    chunk = None
                    if offset is not None:
                        if not records:
                            return refusal(ApiErrorCode.NOT_FOUND), 0
                        if not access:
                            return refusal(ApiErrorCode.FORBIDDEN), 0
                        if expired or not records[0].stored:
                            return refusal(ApiErrorCode.NOT_FOUND), 0
                        size = records[0].size_bytes
                        if offset >= max(1, size):
                            return refusal(ApiErrorCode.VALIDATION), 0
                        data = await read_patch_chunk(reader, records[0], offset)
                        end = offset + len(data)
                        chunk = PatchChunk(
                            offset=offset,
                            data_base64=b64encode(data).decode("ascii"),
                            next_offset=end if end < size else None,
                        )
                if not await body:
                    return refusal(ApiErrorCode.VALIDATION), 0
                page = RunPatches(namespace=ns, run_id=run, items=items, chunk=chunk)
                content = page.model_dump_json().encode()
                if len(content) > PATCH_PAGE_BYTES:
                    return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
                if chunk is not None:
                    rejected = await refresh_result_access(
                        request, authenticator, clock, principal, namespace
                    )
                    if rejected is not None:
                        return rejected, 0
                    async with self.database.read_snapshot(deadline=deadline) as reader:
                        live = await authorized_run(
                            reader,
                            ns,
                            run,
                            NamespaceOperation.RESULT,
                            denied=ApiErrorCode.NOT_FOUND,
                        )
                        if live != target:
                            return refusal(ApiErrorCode.NOT_FOUND), 0
                        current = await read_patches(reader, namespace, run_id, attempt)
                        policies = await read_payload_retentions(
                            reader, namespace, {run_id}, require_version=True
                        )
                    fresh = policies.get(run_id)
                    if fresh is not None and fresh.result_expired(clock.now()):
                        return refusal(ApiErrorCode.NOT_FOUND), 0
                    if current != records or (policy is not None and fresh != policy):
                        return refusal(ApiErrorCode.UNAVAILABLE), 0
                return Response(content, media_type="application/json"), len(items)
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except TimeoutError:
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except (ValueError, RecursionError, OverflowError):
            return refusal(ApiErrorCode.UNAVAILABLE), 0
