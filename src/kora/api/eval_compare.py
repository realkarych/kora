import asyncio
from dataclasses import dataclass
from functools import partial

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.authentication import authenticate_route
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_event_route import READ_BUDGET, bounded_run_read, refusal
from kora.api.run_inputs_route import INPUT_LIMITS
from kora.api.run_result_route import (
    ResultIdentityMismatch,
    ResultTooLarge,
    RunResultRoute,
    RunResultUnavailable,
)
from kora.db.connection import DatabaseSnapshotFailure, DatabaseSnapshotRejected
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.db.namespace_reads import granted_namespace_id
from kora.db.retention import RetentionSnapshotError
from kora.db.retention_reads import PayloadRetention, read_payload_retentions
from kora.db.run_event_reads import (
    read_event_graph,
    read_result_status,
    run_event_scope,
)
from kora.db.run_input_reads import (
    MIN_OBJECT_BYTES,
    RunInputBinding,
    read_params_preview,
)
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.engine.run_input_values import decode_run_input_value
from kora.ir.json import JsonObject
from kora.ir.structured_output import same_descriptor
from kora.models.errors import ApiError, ApiErrorCode, ApiErrorEnvelope, EmptyDetails
from kora.models.eval_compare import (
    INVALID_REQUEST,
    REPORT_BYTES,
    REQUEST_BYTES,
    EvalCaseResult,
    EvalCompareRequest,
    EvalCounts,
    EvalReport,
    Outcome,
    case_change,
)
from kora.models.launchable_graphs import GraphName
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock

FINISHED = CATALOG.register(
    EventSpec(
        "api.eval_compare.finished",
        COMPONENT,
        Level.DEBUG,
        "saved run comparison finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)
INPUT_BYTES = 2 * INPUT_LIMITS.params


def _invalid(message: str) -> Response:
    error = ApiError(
        code=ApiErrorCode.VALIDATION,
        message=message,
        details=EmptyDetails(),
        retryable=False,
        request_id=current_exchange().request_id,
    )
    return error_response(ApiErrorEnvelope(error=error), method="POST")


@dataclass(frozen=True, slots=True)
class _VerifiedRuns:
    namespace_id: str
    statuses: dict[str, str]
    retention: dict[str, PayloadRetention]


async def _verify(
    connection: AsyncConnection, ns: str, graph: str, comparison: EvalCompareRequest
) -> _VerifiedRuns | Response:
    principal = current_exchange().principal
    if principal is None:
        return refusal(ApiErrorCode.UNAUTHENTICATED)
    namespace = await granted_namespace_id(
        connection, ns, authorized_namespace_ids(principal, NamespaceOperation.READ)
    )
    if namespace is None:
        return refusal(ApiErrorCode.NOT_FOUND)
    if not permits(principal, namespace, NamespaceOperation.RESULT):
        return refusal(ApiErrorCode.FORBIDDEN)
    for case in comparison.cases:
        for run in (case.baseline_run_id, case.candidate_run_id):
            if not await run_event_scope(connection, namespace, run[4:]):
                return refusal(ApiErrorCode.NOT_FOUND)
    graph_id = await graph_id_by_name(connection, namespace, graph)
    if graph_id is None:
        return refusal(ApiErrorCode.NOT_FOUND)
    statuses: dict[str, str] = {}
    remaining = INPUT_BYTES
    for case in comparison.cases:
        baseline = None
        for run, version in (
            (case.baseline_run_id, comparison.baseline_version_id),
            (case.candidate_run_id, comparison.candidate_version_id),
        ):
            run_id = run[4:]
            saved = await read_event_graph(connection, namespace, run_id)
            if (
                saved.graph_id != graph_id
                or saved.name != graph
                or saved.version_id != version[3:]
            ):
                return _invalid("Runs must match the graph and pinned versions.")
            status = await read_result_status(connection, namespace, run_id)
            if status is None:
                return refusal(ApiErrorCode.INTERNAL)
            statuses[run] = status
            allowance = min(remaining, INPUT_LIMITS.params)
            if allowance < MIN_OBJECT_BYTES:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET)
            payload = await read_params_preview(
                connection,
                RunInputBinding(namespace, graph_id, saved.version_id, run_id),
                INPUT_LIMITS,
                allowance,
            )
            if payload is None:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET)
            decode_run_input_value(payload, max_bytes=allowance)
            remaining -= len(payload)
            if baseline is not None and baseline != payload:
                return _invalid("Each run pair must have identical saved parameters.")
            baseline = payload
    retention = await read_payload_retentions(
        connection,
        namespace,
        {key[4:] for key, status in statuses.items() if status == "succeeded"},
        for_result=True,
    )
    return _VerifiedRuns(namespace, statuses, retention)


@dataclass(frozen=True, slots=True)
class EvalCompareRoute:
    results: RunResultRoute
    authenticator: Authenticator
    clock: Clock

    def register(self, app: FastAPI) -> None:
        schema = EvalCompareRequest.model_json_schema()
        schema["properties"]["cases"]["items"] = schema.pop("$defs")["EvalCase"]
        app.add_api_route(
            RouteName.EVAL_COMPARE.value,
            self.endpoint,
            methods=["POST"],
            operation_id="compare_evals",
            response_model=EvalReport,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": schema}},
                }
            },
        )

    async def endpoint(
        self, ns: GraphName, graph: GraphName, request: Request
    ) -> Response:
        if request.scope.get("query_string") or request.headers.getlist(
            "content-type"
        ) != ["application/json"]:
            return _invalid("Send application/json without query parameters.")
        payload = bytearray()
        return await bounded_run_read(
            request,
            FINISHED,
            partial(self.read, ns, graph, request, payload),
            max_body=REQUEST_BYTES,
            capture=payload,
        )

    async def read(
        self,
        ns: str,
        graph: str,
        request: Request,
        payload: bytearray,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        scoped.set()
        try:
            async with asyncio.timeout_at(deadline):
                await body
            try:
                comparison = EvalCompareRequest.decode(payload)
            except ValueError:
                return _invalid(INVALID_REQUEST), 0
            async with self.results.database.read_snapshot(
                deadline=deadline
            ) as connection:
                runs = await _verify(connection, ns, graph, comparison)
            if isinstance(runs, Response):
                return runs, 0
            async with asyncio.timeout_at(deadline):
                outcomes = await self.compare(runs, comparison)
                principal = current_exchange().principal
                current = await authenticate_route(
                    request,
                    self.authenticator,
                    self.clock,
                    "user",
                    current_authority=True,
                )
                if isinstance(current, ApiErrorEnvelope):
                    return error_response(current, method=request.method), 0
                if (
                    principal is None
                    or current.owner != principal.owner
                    or current.token_id != principal.token_id
                ):
                    return refusal(ApiErrorCode.FORBIDDEN), 0
                if not permits(current, runs.namespace_id, NamespaceOperation.READ):
                    return refusal(ApiErrorCode.NOT_FOUND), 0
                if not permits(current, runs.namespace_id, NamespaceOperation.RESULT):
                    return refusal(ApiErrorCode.FORBIDDEN), 0
            now = self.clock.now()
            for identity, policy in runs.retention.items():
                if policy.result_expired(now):
                    outcomes["run_" + identity] = "missing"
            report = self.report(graph, comparison, outcomes)
            content = report.model_dump_json().encode()
            if len(content) > REPORT_BYTES:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except RetentionSnapshotError:
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except (TimeoutError, ResultTooLarge):
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except (ValueError, ResultIdentityMismatch):
            return refusal(ApiErrorCode.INTERNAL), 0
        return Response(content, media_type="application/json"), len(report.cases)

    async def outcome(
        self, runs: _VerifiedRuns, run: str, version: str, expected: JsonObject
    ) -> Outcome:
        status = runs.statuses[run]
        if status in ("pending", "running", "failed", "cancelled"):
            return status
        if status != "succeeded":
            raise ResultIdentityMismatch()
        policy = runs.retention.get(run[4:])
        if policy and policy.result_expired(self.clock.now()):
            return "missing"
        try:
            result = await self.results.verified(
                runs.namespace_id, run[4:], version_id=version
            )
        except (RunResultUnavailable, ValidationError):
            return "unavailable"
        if result is None:
            return "missing"
        return (
            "pass"
            if same_descriptor(dict(result[0].output), dict(expected))
            else "fail"
        )

    async def compare(
        self, runs: _VerifiedRuns, comparison: EvalCompareRequest
    ) -> dict[str, Outcome]:
        outcomes: dict[str, Outcome] = {}
        for case in comparison.cases:
            outcomes[case.baseline_run_id] = await self.outcome(
                runs,
                case.baseline_run_id,
                comparison.baseline_version_id,
                case.expected,
            )
            outcomes[case.candidate_run_id] = await self.outcome(
                runs,
                case.candidate_run_id,
                comparison.candidate_version_id,
                case.expected,
            )
        return outcomes

    def report(
        self, graph: str, comparison: EvalCompareRequest, outcomes: dict[str, Outcome]
    ) -> EvalReport:
        cases: list[EvalCaseResult] = []
        for case in comparison.cases:
            baseline = outcomes[case.baseline_run_id]
            candidate = outcomes[case.candidate_run_id]
            cases.append(
                EvalCaseResult(
                    id=case.id,
                    baseline_run_id=case.baseline_run_id,
                    candidate_run_id=case.candidate_run_id,
                    baseline=baseline,
                    candidate=candidate,
                    change=case_change(baseline, candidate),
                )
            )
        return EvalReport(
            graph=graph,
            baseline_version_id=comparison.baseline_version_id,
            candidate_version_id=comparison.candidate_version_id,
            cases=tuple(cases),
            counts=EvalCounts.from_cases(tuple(cases)),
        )
