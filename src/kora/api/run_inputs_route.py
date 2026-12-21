import asyncio
from dataclasses import dataclass
from functools import partial

from starlette.requests import Request
from starlette.responses import Response

from kora.api.exchange import COMPONENT, current_exchange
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
from kora.db.run_event_reads import read_event_graph
from kora.db.run_input_reads import (
    RunInputBinding,
    RunInputReadLimits,
    read_params_preview,
)
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.run_input_values import decode_run_input_value
from kora.engine.start_records import MAX_PARAMS_BYTES
from kora.ir.vcs_ref_json import lexical_depth_valid
from kora.models.artifacts import ARTIFACT_JSON_MAX_DEPTH, ARTIFACT_PREVIEW_MAX_BYTES
from kora.models.errors import ApiErrorCode
from kora.models.graphs import OpaqueObject
from kora.models.run_inputs import INPUTS_BYTES, RunInputs
from kora.observability import CATALOG, EventSpec, FieldKind, Level

INPUT_LIMITS = RunInputReadLimits(4096, MAX_PARAMS_BYTES, MAX_PARAMS_BYTES)
FINISHED = CATALOG.register(
    EventSpec(
        "api.run_inputs.finished",
        COMPONENT,
        Level.DEBUG,
        "run inputs read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


@dataclass(frozen=True, slots=True)
class RunInputsRoute:
    database: Database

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
                    connection,
                    ns,
                    run,
                    NamespaceOperation.READ,
                    denied=ApiErrorCode.NOT_FOUND,
                )
                if isinstance(target, Response):
                    return target, 0
                namespace, run_id = target
                principal = current_exchange().principal
                if principal is None or not permits(
                    principal, namespace, NamespaceOperation.RESULT
                ):
                    return refusal(ApiErrorCode.FORBIDDEN), 0
                scoped.set()
                if request.scope.get("query_string") or (
                    body.done() and not body.result()
                ):
                    return refusal(ApiErrorCode.VALIDATION), 0
                graph = await read_event_graph(connection, namespace, run_id)
                payload = await read_params_preview(
                    connection,
                    RunInputBinding(
                        namespace, graph.graph_id, graph.version_id, run_id
                    ),
                    INPUT_LIMITS,
                    ARTIFACT_PREVIEW_MAX_BYTES,
                )
            params = None
            if payload is not None and lexical_depth_valid(
                payload, ARTIFACT_JSON_MAX_DEPTH
            ):
                params = OpaqueObject(
                    decode_run_input_value(
                        payload, max_bytes=ARTIFACT_PREVIEW_MAX_BYTES
                    )
                )
            inputs = RunInputs(
                run_id=run,
                graph=graph.name,
                graph_version_id="gv_" + graph.version_id,
                graph_version_number=graph.number,
                truncated=params is None,
                params=params,
            )
            content = inputs.model_dump_json().encode()
            if len(content) > INPUTS_BYTES:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except ValueError:
            return refusal(ApiErrorCode.INTERNAL), 0
        return Response(content, media_type="application/json"), 1
