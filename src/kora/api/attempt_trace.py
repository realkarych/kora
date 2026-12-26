import asyncio
import hmac
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal
from urllib.parse import parse_qsl

from fastapi import FastAPI
from sqlalchemy.engine import RowMapping
from starlette.requests import Request
from starlette.responses import Response

from kora.api.authentication import authenticate_route
from kora.api.console_routes import ConsoleRoutes, console_error
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.graph_deployment_limits import IDENTITY
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_event_query import INVALID_CURSOR
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    page_refusal,
    refusal,
)
from kora.api.run_result_route import RunResultUnavailable
from kora.db.attempt_trace import owned_attempt, trace_row
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.cost_reads import required_text
from kora.db.retention_reads import PayloadRetention, read_payload_retentions
from kora.engine.attempt_trace import (
    BINDING_BYTES,
    PROFILE,
    VerifiedPrompt,
    observed_request,
    prompt_basis,
    request_descriptor,
    saved_diagnosis,
    verified_prompt,
)
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.report_inputs import SummarySource
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref_json import canonical_bytes, lexical_depth_valid
from kora.models.artifacts import ARTIFACT_JSON_MAX_DEPTH
from kora.models.attempt_trace import (
    AttemptTraceHeader,
    AttemptTraceOutlineResponse,
    AttemptTracePromptResponse,
    AttemptTraceQuery,
    AttemptTraceResponse,
    AttemptTraceValidationResponse,
    RequestState,
    SectionStatus,
    TraceSection,
    TraceSpanSummary,
    ValidationDiagnosis,
)
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope, TraceUnavailableDetails
from kora.models.run_events import PAGE_BYTES, ULID_PATTERN
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Authenticator, Principal
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_claim_wire import MAX_REQUEST_DESCRIPTOR_BYTES

FINISHED = CATALOG.register(
    EventSpec(
        "api.attempt_trace.finished",
        COMPONENT,
        Level.DEBUG,
        "attempt trace read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)
WRAPPER_NOTE = (
    "This is the rendered Kora prompt. The harness adds its own instructions "
    "and may supply the schema separately."
)
Reader = Callable[[str, str, str, ClaimRequestDescriptor], Awaitable[JsonObject]]
Availability = Literal["present", "unavailable", "missing", "expired"]


def _query(raw: bytes) -> AttemptTraceQuery:
    if len(raw) > 2048:
        raise ValueError()
    pairs = parse_qsl(
        raw.decode("ascii"),
        strict_parsing=True,
        keep_blank_values=True,
        errors="strict",
        encoding="ascii",
        max_num_fields=4,
    )
    options: dict[str, str | int] = {}
    for key, value in pairs:
        if key in options:
            raise ValueError()
        if key in ("limit", "max_bytes"):
            if not re.fullmatch("[1-9][0-9]{0,5}", value):
                raise ValueError()
            options[key] = int(value)
        else:
            options[key] = value
    return AttemptTraceQuery.model_validate(options)


def _unavailable(expired: bool) -> Response:
    return refusal(
        ApiErrorCode.NOT_FOUND,
        TraceUnavailableDetails(
            reason="trace_expired" if expired else "trace_unavailable"
        ),
    )


def _span(
    header: AttemptTraceHeader, start: datetime | None, end: datetime | None
) -> TraceSpanSummary:
    duration = None
    if start is not None and end is not None and end >= start:
        duration = (end - start) // timedelta(milliseconds=1)
    return TraceSpanSummary(
        span_id=header.attempt_id,
        parent_span_id=None,
        kind="attempt",
        name=header.node_path,
        status="ok"
        if header.status == "succeeded"
        else "error"
        if header.status == "failed"
        else "cancelled"
        if header.status == "cancelled"
        else "unknown",
        started_at=start.isoformat() if start else None,
        ended_at=end.isoformat() if end else None,
        duration_ms=duration,
    )


def _section(data: bytes) -> SectionStatus:
    return SectionStatus(
        availability="present",
        source_bytes=len(data),
        retained_bytes=len(data),
        digest=sha256(data).hexdigest(),
    )


@dataclass(frozen=True, slots=True, repr=False)
class _Cursor:
    key: bytes
    scope: bytes

    def _sign(self, payload: str) -> str:
        return hmac.digest(self.key, self.scope + payload.encode(), "sha256").hex()

    def encode(self, offset: int, digest: str) -> str:
        payload = f"{offset:08x}" + self._sign("evidence:" + digest)
        return payload + self._sign(payload)

    def accepts(self, value: str) -> bool:
        return bool(re.fullmatch("[0-9a-f]{136}", value)) and hmac.compare_digest(
            value[72:], self._sign(value[:72])
        )

    def offset(self, value: str | None, prompt: bytes, digest: str) -> int | None:
        if value is None:
            return 0
        offset = int(value[:8], 16)
        if (
            not hmac.compare_digest(value[8:72], self._sign("evidence:" + digest))
            or not 0 < offset < len(prompt)
            or prompt[offset] & 0xC0 == 0x80
        ):
            return None
        return offset


def _page(
    header: AttemptTraceHeader,
    query: AttemptTraceQuery,
    prompt: VerifiedPrompt,
    state: RequestState,
    cursor: _Cursor,
    digest: str,
) -> AttemptTracePromptResponse | Response:
    data = prompt.prompt
    start = cursor.offset(query.cursor, data, digest)
    if start is None:
        return page_refusal(INVALID_CURSOR)
    end = min(start + query.max_bytes, len(data))
    while end < len(data) and data[end] & 0xC0 == 0x80:
        end -= 1
    chunk = data[start:end].decode()
    inputs = prompt.inputs if start == 0 else None
    if inputs is not None:
        payload = canonical_bytes(inputs)
        if len(payload) + end - start > query.max_bytes or not lexical_depth_valid(
            payload, ARTIFACT_JSON_MAX_DEPTH
        ):
            inputs = None
    return AttemptTracePromptResponse(
        **header.model_dump(),
        request_state=state,
        render_profile=PROFILE,
        instruction_digest=prompt.instruction_digest,
        schema_digest=prompt.schema_digest,
        harness_wrapper_note=WRAPPER_NOTE,
        prompt_chunk=chunk,
        offset_bytes=start,
        total_bytes=len(data),
        truncated=end < len(data),
        next_cursor=cursor.encode(end, digest) if end < len(data) else None,
        resolved_inputs=inputs,
        resolved_inputs_truncated=prompt.inputs is not None and inputs is None,
    )


def _expired(policy: PayloadRetention | None, clock: Clock) -> bool:
    if policy is None:
        return False
    now = clock.now()
    return policy.artifact_expired("AgentSession", now) or policy.artifact_expired(
        "StructuredOutput", now
    )


@dataclass(frozen=True, slots=True, repr=False)
class _Snapshot:
    namespace: str
    header: AttemptTraceHeader
    row: RowMapping
    policy: PayloadRetention | None
    expired: bool
    cursor: _Cursor
    descriptor: ClaimRequestDescriptor | None = None
    basis: SummarySource | None = None
    diagnosis: ValidationDiagnosis | None = None
    state: RequestState = "unknown"
    model: str | None = None

    def prompt_availability(self, expired: bool) -> Availability:
        if self.header.node_kind != "agent" or not self.row["has_request"]:
            return "unavailable"
        if (
            expired
            or self.descriptor is None
            or self.descriptor.payload_state in ("expired", "expiring")
        ):
            return "expired"
        return self.descriptor.payload_state

    def project(
        self,
        query: AttemptTraceQuery,
        prompt: VerifiedPrompt | None,
        expired: bool,
    ) -> AttemptTraceResponse | Response:
        availability: dict[TraceSection, Availability] = {
            "prompt": self.prompt_availability(expired),
            "validation": "expired"
            if expired and self.row["has_error"]
            else "present"
            if not expired and self.diagnosis is not None
            else "unavailable",
            "raw_output": "unavailable",
            "turns": "unavailable",
        }
        if availability["prompt"] != "present":
            prompt = None
        diagnosis = self.diagnosis if availability["validation"] == "present" else None
        header = self.header
        if query.view != "outline" and availability[query.view] != "present":
            return _unavailable(availability[query.view] == "expired")
        if query.view == "prompt":
            if prompt is None or self.descriptor is None:
                return refusal(ApiErrorCode.UNAVAILABLE)
            return _page(
                header, query, prompt, self.state, self.cursor, self.descriptor.digest
            )
        if query.view == "validation":
            return AttemptTraceValidationResponse(
                **header.model_dump(),
                diagnosis=diagnosis,
                candidate_index=None,
                schema_digest=prompt.schema_digest if prompt else None,
            )
        sections: dict[TraceSection, SectionStatus] = {
            name: SectionStatus(availability=state)
            for name, state in availability.items()
        }
        if prompt is not None:
            sections["prompt"] = _section(prompt.prompt)
        if diagnosis is not None:
            sections["validation"] = _section(diagnosis.model_dump_json().encode())
        return AttemptTraceOutlineResponse(
            **header.model_dump(),
            request_state=self.state if prompt else "unavailable",
            harness=prompt.harness if prompt else None,
            model=self.model if prompt else None,
            instruction_digest=prompt.instruction_digest if prompt else None,
            schema_digest=prompt.schema_digest if prompt else None,
            harness_wrapper_note=WRAPPER_NOTE if prompt else None,
            sections=sections,
            validation_diagnosis=diagnosis,
            spans=[_span(header, self.row["started_at"], self.row["finished_at"])],
            turn_count=None,
            tool_call_count=None,
            next_recommended_view="validation"
            if diagnosis
            else "prompt"
            if prompt
            else None,
        )


@dataclass(frozen=True, slots=True)
class AttemptTraceRoute:
    database: Database
    reader: Reader
    key: bytes = field(
        default_factory=lambda: secrets.token_bytes(32), repr=False, init=False
    )

    def register(
        self,
        framework: FastAPI,
        authenticator: Authenticator,
        clock: Clock,
        console: ConsoleRoutes | None,
    ) -> None:
        async def trace(ns: str, run: str, attempt: str, request: Request) -> Response:
            read = _TraceRead(self, authenticator, clock, ns, run, attempt, request)
            return await bounded_run_read(request, FINISHED, read.load, max_body=0)

        properties = AttemptTraceQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.ATTEMPT_TRACE.value,
            trace,
            methods=["GET"],
            operation_id="get_attempt_trace",
            response_model=AttemptTraceResponse,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {"name": name, "in": "query", "schema": properties[name]}
                    for name in AttemptTraceQuery.model_fields
                ]
            },
        )
        if console is None:
            return
        if console.database is not self.database:
            raise ValueError("Console and attempt trace must use the same database.")

        async def browser(
            ns: str, run: str, attempt: str, request: Request
        ) -> Response:
            if not console.prepare_read(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            return await trace(ns, run, attempt, request)

        framework.add_api_route(
            RouteName.CONSOLE_ATTEMPT_TRACE.value,
            browser,
            methods=["GET"],
            include_in_schema=False,
        )


@dataclass(frozen=True, slots=True, repr=False)
class _TraceRead:
    route: AttemptTraceRoute
    authenticator: Authenticator
    clock: Clock
    ns: str
    run: str
    attempt: str
    request: Request

    async def snapshot(
        self, deadline: float, query: AttemptTraceQuery, *, prepare: bool
    ) -> _Snapshot | Response:
        async with self.route.database.read_snapshot(deadline=deadline) as connection:
            target = await authorized_run(
                connection,
                self.ns,
                self.run,
                NamespaceOperation.READ,
                denied=ApiErrorCode.NOT_FOUND,
            )
            if isinstance(target, Response):
                return target
            namespace, run_id = target
            if not re.fullmatch(f"att_{ULID_PATTERN}", self.attempt):
                return refusal(ApiErrorCode.VALIDATION)
            identity = self.attempt[4:]
            if not await owned_attempt(connection, namespace, run_id, identity):
                return refusal(ApiErrorCode.NOT_FOUND)
            principal = current_exchange().principal
            if principal is None or not permits(
                principal, namespace, NamespaceOperation.RESULT
            ):
                return refusal(ApiErrorCode.FORBIDDEN)
            scope = canonical_bytes(
                {
                    "scope": [
                        principal.owner,
                        principal.token_id,
                        namespace,
                        self.run,
                        self.attempt,
                        query.view,
                    ]
                }
            )
            cursor = _Cursor(self.route.key, scope)
            if query.cursor is not None and not cursor.accepts(query.cursor):
                return page_refusal(INVALID_CURSOR)
            policies = await read_payload_retentions(connection, namespace, {run_id})
            policy = policies.get(run_id)
            expired = _expired(policy, self.clock)
            row = await trace_row(
                connection,
                namespace,
                run_id,
                identity,
                expired=expired,
                descriptor_bytes=MAX_REQUEST_DESCRIPTOR_BYTES,
                binding_bytes=BINDING_BYTES,
            )
            status = row["status"]
            header = AttemptTraceHeader(
                namespace=self.ns,
                run_id=self.run,
                attempt_id=self.attempt,
                node_path=row["node_path"],
                node_kind=row["kind"],
                attempt_number=row["number"],
                subgraph_attempt=row["subgraph_attempt"],
                status="queued"
                if status == "created"
                else "failed"
                if status == "lost"
                else "running"
                if status in ("claimed", "submitted", "finishing")
                else status,
                error_class=ErrorClass(row["error_class"]).value
                if row["error_class"]
                else None,
                view=query.view,
            )
            if expired or query.view in ("raw_output", "turns"):
                return _Snapshot(namespace, header, row, policy, expired, cursor)
            descriptor = request_descriptor(row) if row["kind"] == "agent" else None
            basis = None
            state: RequestState = "unknown"
            model = None
            diagnosis = saved_diagnosis(row)
            if (
                descriptor
                and descriptor.payload_state == "present"
                and (query.view != "validation" or diagnosis)
            ):
                if prepare:
                    basis = await prompt_basis(
                        connection, namespace, run_id, row, IDENTITY
                    )
                else:
                    state, model = await observed_request(connection, row, identity)
            return _Snapshot(
                namespace,
                header,
                row,
                policy,
                False,
                cursor,
                descriptor,
                basis,
                diagnosis,
                state,
                model,
            )

    async def reauthenticate(
        self, before: Principal, namespace: str
    ) -> Response | None:
        exchange = current_exchange()
        if exchange.authorize_run_read is not None:
            denied = await exchange.authorize_run_read()
            if denied is not None:
                return denied
            live = exchange.principal
        else:
            live = await authenticate_route(
                self.request,
                self.authenticator,
                self.clock,
                "user",
                current_authority=True,
            )
            if isinstance(live, ApiErrorEnvelope):
                return error_response(live, method="GET")
        if (
            live is None
            or live.owner != before.owner
            or live.token_id != before.token_id
        ):
            return refusal(ApiErrorCode.FORBIDDEN)
        if not permits(live, namespace, NamespaceOperation.READ):
            return refusal(ApiErrorCode.NOT_FOUND)
        if not permits(live, namespace, NamespaceOperation.RESULT):
            return refusal(ApiErrorCode.FORBIDDEN)
        exchange.principal = live
        return None

    async def load(
        self, deadline: float, scoped: asyncio.Event, body: asyncio.Future[bool]
    ) -> tuple[Response, int]:
        try:
            query = _query(self.request.scope.get("query_string", b""))
        except ValueError:
            return refusal(ApiErrorCode.VALIDATION), 0
        try:
            async with asyncio.timeout_at(deadline):
                before = await self.snapshot(deadline, query, prepare=True)
                if isinstance(before, Response):
                    return before, 0
                scoped.set()
                if not await body:
                    return refusal(ApiErrorCode.VALIDATION), 0
                principal = current_exchange().principal
                if principal is None:
                    return refusal(ApiErrorCode.UNAUTHENTICATED), 0
                prompt = None
                if (
                    before.basis
                    and before.descriptor
                    and not _expired(before.policy, self.clock)
                ):
                    try:
                        document = await self.route.reader(
                            before.namespace,
                            self.run[4:],
                            self.attempt[4:],
                            before.descriptor,
                        )
                        prompt = verified_prompt(
                            before.basis,
                            document,
                            self.attempt[4:],
                            required_text(before.row["execution_contract_digest"]),
                        )
                    except (RunResultUnavailable, ValueError, OSError, RecursionError):
                        prompt = None
                rejected = await self.reauthenticate(principal, before.namespace)
                if rejected is not None:
                    return rejected, 0
                after = await self.snapshot(deadline, query, prepare=False)
                if isinstance(after, Response):
                    return after, 0
                if (
                    after.namespace != before.namespace
                    or before.row["node_id"] != after.row["node_id"]
                ):
                    return refusal(ApiErrorCode.NOT_FOUND), 0
                expired = (
                    before.expired
                    or after.expired
                    or _expired(after.policy, self.clock)
                )
                if (
                    not expired
                    and after.prompt_availability(False) == "present"
                    and (query.view in ("outline", "prompt") or after.diagnosis)
                    and (
                        prompt is None
                        or before.descriptor != after.descriptor
                        or before.row["input_bindings"] != after.row["input_bindings"]
                        or before.row["graph_version_id"]
                        != after.row["graph_version_id"]
                        or before.header.node_path != after.header.node_path
                    )
                ):
                    return refusal(ApiErrorCode.UNAVAILABLE), 0
                response = after.project(query, prompt, expired)
                if isinstance(response, Response):
                    return response, 0
                content = response.model_dump_json().encode()
                if len(content) > PAGE_BYTES:
                    return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
                return Response(content, media_type="application/json"), 1
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except TimeoutError:
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except (ValueError, RecursionError, OverflowError):
            return refusal(ApiErrorCode.UNAVAILABLE), 0
