import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from anyio import CancelScope
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.authentication import authenticate_route
from kora.api.errors import MESSAGES, parameter_error
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_event_query import (
    InvalidPageParameter,
    RunEventPosition,
    decode_event_position,
    parse_event_query,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    complete,
)
from kora.db.namespace_reads import granted_namespace_id
from kora.db.run_event_page_v1 import ACTOR_BYTES
from kora.db.run_event_reads import (
    EventDetails,
    NativeRunEvent,
    RunEventReadRejected,
    read_event_details,
    read_event_graph,
    read_run_event_page,
    run_event_scope,
)
from kora.db.run_failure_summary import ENCODINGS
from kora.db.types import normalise_timestamp
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.ir.parameter_issue import ParameterIssue
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.errors import (
    ApiError,
    ApiErrorCode,
    ApiErrorEnvelope,
    ConflictDetails,
    EmptyDetails,
    ReadProjectionDetails,
    ResultConflictDetails,
    TraceUnavailableDetails,
)
from kora.models.run_events import (
    PAGE_BYTES,
    ULID_PATTERN,
    AdmissionWaitReason,
    EventNodePath,
    EventReason,
    EventTargets,
    RunEvent,
    RunEventPage,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Authenticator, Principal
from kora.protocols.time import Clock

READ_BUDGET = ConflictDetails(reason="read_budget_exceeded")
FINISHED = CATALOG.register(
    EventSpec(
        "api.run_events.finished",
        COMPONENT,
        Level.DEBUG,
        "run event metadata read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


def _text(value: object, encoding: str) -> str:
    if not isinstance(value, bytes):
        raise RunEventReadRejected()
    try:
        return value.decode(encoding)
    except UnicodeError:
        raise RunEventReadRejected() from None


def _timestamp(value: object, encoding: str) -> datetime:
    if isinstance(value, datetime):
        return normalise_timestamp(value)
    raw = _text(value, encoding)
    try:
        moment = normalise_timestamp(datetime.fromisoformat(raw))
    except ValueError:
        raise RunEventReadRejected() from None
    if moment.isoformat(timespec="microseconds") != raw:
        raise RunEventReadRejected()
    return moment


def _public_identity(value: object, prefix: str) -> object:
    return prefix + value if isinstance(value, str) else value


REASON = TypeAdapter(EventReason)
WAIT_REASON = TypeAdapter(AdmissionWaitReason)
TARGETS = TypeAdapter(EventTargets)
NODE_PATH = TypeAdapter(EventNodePath)
DEBUG_KINDS = frozenset(
    {
        "branch.selected",
        "branch.output_rejected",
        "attempt.failed",
        "node.failed",
        "run.failed",
    }
)


def event_reason(fields: EventDetails) -> EventReason | None:
    for raw in (fields.reason, fields.error_class, fields.deadline, fields.failure):
        if not isinstance(raw, str):
            continue
        try:
            return REASON.validate_json(raw)
        except ValidationError:
            continue
    return None


def event_debug_fields(event: RunEvent, fields: EventDetails | None) -> RunEvent:
    if fields is None:
        return event
    selected = event.selected_targets
    reason = event.reason
    if event.kind == "branch.selected":
        if not isinstance(fields.targets, str):
            return event
        try:
            selected = TARGETS.validate_json(fields.targets)
        except ValidationError:
            return event
    elif event.kind == "node.waiting":
        if not event.can_report_wait_reason or not isinstance(fields.reason, str):
            return event
        try:
            reason = WAIT_REASON.validate_json(fields.reason)
        except ValidationError:
            return event
    else:
        reason = event_reason(fields)
        if reason is None:
            return event
    return RunEvent(
        id=event.id,
        kind=event.kind,
        at=event.at,
        actor=event.actor,
        run_id=event.run_id,
        node_instance_id=event.node_instance_id,
        attempt_id=event.attempt_id,
        node_path=event.node_path,
        selected_targets=selected,
        reason=reason,
    )


def decode_run_event(row: NativeRunEvent, run: str) -> RunEvent:
    identity, kind, at, actor, node, attempt, encoding_number, owned, path = row
    if owned not in (True, 1) or type(encoding_number) is not int:
        raise RunEventReadRejected()
    if not 1 <= encoding_number <= len(ENCODINGS):
        raise RunEventReadRejected()
    encoding = ENCODINGS[encoding_number - 1]
    event_kind = _text(kind, encoding)
    if "\0" in event_kind:
        raise RunEventReadRejected()
    node_path = None
    if path is not None:
        try:
            node_path = NODE_PATH.validate_python(_text(path, encoding))
        except (ValidationError, RunEventReadRejected):
            node_path = None
    return RunEvent.model_validate(
        {
            "id": _public_identity(identity, "event_"),
            "kind": event_kind,
            "at": _timestamp(at, encoding),
            "actor": decode_strict_json(
                _text(actor, encoding).encode(), ACTOR_BYTES, 1
            ),
            "run_id": run,
            "node_instance_id": _public_identity(node, "node_"),
            "attempt_id": _public_identity(attempt, "att_"),
            "node_path": node_path,
            "reason": "cancelled"
            if event_kind in ("run.cancelled", "node.cancelled", "attempt.cancelled")
            else None,
        }
    )


def page_refusal(issue: ParameterIssue) -> Response:
    return error_response(
        parameter_error(issue, request_id=current_exchange().request_id), method="GET"
    )


def refusal(
    code: ApiErrorCode,
    details: ConflictDetails
    | ResultConflictDetails
    | ReadProjectionDetails
    | TraceUnavailableDetails
    | None = None,
) -> Response:
    message = MESSAGES[code]
    if (
        code is ApiErrorCode.VALIDATION
        and current_exchange().route == RouteName.EVAL_COMPARE
    ):
        message = "The comparison request must fit within 64 KiB."
    elif isinstance(details, ResultConflictDetails):
        message = "The run has no successful result. Check runs or events."
    elif isinstance(details, TraceUnavailableDetails):
        message = "This attempt trace section is unavailable."
    elif details is not None:
        route = current_exchange().route
        if route in (RouteName.RUN_RESULT, RouteName.CONSOLE_RESULT):
            message = "The saved result exceeded the read limit."
        elif route == RouteName.EVAL_COMPARE:
            message = (
                "The comparison reached a time or size limit. "
                "If the service was busy, compare the same saved runs later. "
                "For large sets, try fewer cases."
            )
        elif route in (RouteName.RUN_INPUTS, RouteName.CONSOLE_INPUTS):
            message = "The run inputs exceeded the read limit."
        elif route in (RouteName.RUN_COST, RouteName.CONSOLE_COST):
            message = "The run cost exceeded the read limit."
        elif route in (RouteName.RUN_PATCHES, RouteName.CONSOLE_RUN_PATCHES):
            message = "The Git patch request exceeded the read limit."
        elif route in (
            RouteName.LAUNCHABLE_GRAPH,
            RouteName.CONSOLE_GRAPH,
            RouteName.GRAPH_TOPOLOGY,
            RouteName.CONSOLE_TOPOLOGY,
        ):
            message = "The graph details exceeded the read limit."
        elif route in (RouteName.RUN_REVIEW, RouteName.CONSOLE_REVIEW_RUN):
            if current_exchange().method == "POST":
                message = (
                    "The review request reached a time or size limit. "
                    "For actions that save an entry, check the saved assessment or "
                    "review before retrying with the same request key. "
                    "You can retry previews and drafts."
                )
            else:
                message = "The run review reached a time or size limit. Retry later."
        else:
            message = "Reduce the page limit and retry."
    error = ApiError(
        code=code,
        message=message,
        retryable=code is ApiErrorCode.UNAVAILABLE
        or isinstance(details, ResultConflictDetails)
        and details.reason == "run_in_progress",
        details=details or EmptyDetails(),
        request_id=current_exchange().request_id,
    )
    return error_response(ApiErrorEnvelope(error=error), method="GET")


async def authorized_run(
    connection: AsyncConnection,
    ns: str,
    run: str,
    operation: NamespaceOperation,
    *,
    denied: ApiErrorCode = ApiErrorCode.FORBIDDEN,
) -> tuple[str, str] | Response:
    principal = current_exchange().principal
    if principal is None:
        raise RuntimeError("An authenticated user is required.")
    namespace = await granted_namespace_id(
        connection, ns, authorized_namespace_ids(principal, operation)
    )
    if namespace is None:
        return refusal(denied)
    if re.fullmatch(f"run_{ULID_PATTERN}", run) is None:
        return refusal(ApiErrorCode.VALIDATION)
    run_id = run[4:]
    if not await run_event_scope(connection, namespace, run_id):
        return refusal(ApiErrorCode.NOT_FOUND)
    return namespace, run_id


async def refresh_result_access(
    request: Request,
    authenticator: Authenticator,
    clock: Clock,
    before: Principal,
    namespace: str,
) -> Response | None:
    exchange = current_exchange()
    if exchange.authorize_run_read is not None:
        denied = await exchange.authorize_run_read()
        if denied is not None:
            return denied
        live = exchange.principal
    else:
        live = await authenticate_route(
            request,
            authenticator,
            clock,
            "user",
            current_authority=True,
        )
        if isinstance(live, ApiErrorEnvelope):
            return error_response(live, method="GET")
    if live is None or live.owner != before.owner or live.token_id != before.token_id:
        return refusal(ApiErrorCode.FORBIDDEN)
    if not permits(live, namespace, NamespaceOperation.READ):
        return refusal(ApiErrorCode.NOT_FOUND)
    if not permits(live, namespace, NamespaceOperation.RESULT):
        return refusal(ApiErrorCode.FORBIDDEN)
    exchange.principal = live
    return None


async def watch_request(
    request: Request,
    scoped: asyncio.Event,
    body: asyncio.Future[bool],
    remaining: int,
    capture: bytearray | None = None,
) -> ApiErrorCode:
    browser = current_exchange().authorize_run_read is not None
    while (message := await request.receive())["type"] != "http.disconnect":
        remaining = max(-1, remaining - len(message.get("body", b"")))
        if remaining < 0 and (not browser or scoped.is_set()):
            await scoped.wait()
            return ApiErrorCode.VALIDATION
        if capture is not None and remaining >= 0 and not body.done():
            capture.extend(message.get("body", b""))
        if not body.done() and (remaining < 0 or not message.get("more_body", False)):
            body.set_result(remaining >= 0)
        del message
        await asyncio.sleep(0)
    return ApiErrorCode.UNAVAILABLE


async def bounded_run_read(
    request: Request,
    finished: EventSpec,
    load: Callable[
        [float, asyncio.Event, asyncio.Future[bool]], Awaitable[tuple[Response, int]]
    ],
    *,
    timeout_seconds: int = 5,
    timer: asyncio.Timeout | None = None,
    max_body: int = MAX_REQUEST_BYTES,
    capture: bytearray | None = None,
    oversized: Callable[[], Response] | None = None,
) -> Response:
    exchange = current_exchange()
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + timeout_seconds
    rows = size = 0
    scoped = asyncio.Event()
    body: asyncio.Future[bool] = loop.create_future()

    async def read() -> tuple[Response, int]:
        nonlocal deadline
        if (authorize := exchange.authorize_run_read) is not None:
            if (rejected := await authorize()) is not None:
                return rejected, 0
            deadline = loop.time() + timeout_seconds
        return await load(deadline, scoped, body)

    def ingress_refusal(code: ApiErrorCode) -> Response:
        if code is ApiErrorCode.VALIDATION and oversized is not None:
            return oversized()
        return refusal(code)

    page = asyncio.create_task(read())
    ingress = asyncio.create_task(
        watch_request(request, scoped, body, max_body, capture)
    )
    try:
        try:
            await asyncio.wait((page, ingress), return_when=asyncio.FIRST_COMPLETED)
            if ingress.done():
                return ingress_refusal(ingress.result())
            response, rows = page.result()
            if timer is not None and (adjusted := timer.when()) is not None:
                deadline = adjusted
            if response.status_code == 200 and not body.done():
                await asyncio.wait(
                    (body, ingress),
                    timeout=deadline - loop.time(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if ingress.done():
                    response, rows = ingress_refusal(ingress.result()), 0
        finally:
            for task in (page, ingress):
                task.cancel()
            with CancelScope(shield=True):
                await complete(asyncio.gather(page, ingress, return_exceptions=True))
        if response.status_code == 200:
            if not body.done() or loop.time() >= deadline:
                rows = 0
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET)
            size = len(response.body)
        return response
    finally:
        exchange.logger.emit(
            finished,
            code=exchange.code,
            rows=rows,
            bytes=size,
            duration_ms=int((loop.time() - started) * 1000),
        )


@dataclass(frozen=True, slots=True)
class RunEventRoute:
    database: Database
    clock: Clock

    async def __call__(self, ns: str, run: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.page, ns, run, request)
        )

    async def page(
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
                    connection, ns, run, NamespaceOperation.READ
                )
                if isinstance(target, Response):
                    return target, 0
                namespace, run_id = target
                scoped.set()
                if body.done() and not body.result():
                    return refusal(ApiErrorCode.VALIDATION), 0
                try:
                    query = parse_event_query(request.scope.get("query_string", b""))
                    position = decode_event_position(query, namespace, run_id)
                except InvalidPageParameter as error:
                    return page_refusal(error.issue), 0
                except ValueError:
                    return refusal(ApiErrorCode.VALIDATION), 0
                observed_at = self.clock.now()
                native_rows = await read_run_event_page(
                    connection,
                    namespace,
                    run_id,
                    None if position is None else position.ceiling,
                    None if position is None else position.after,
                    query.limit,
                )
                graph = await read_event_graph(connection, namespace, run_id)
                items = tuple(decode_run_event(row, run) for row in native_rows)
                metadata = await read_event_details(
                    connection,
                    namespace,
                    run_id,
                    tuple(
                        item.id.removeprefix("event_")
                        for item in items[: query.limit]
                        if item.kind in DEBUG_KINDS or item.can_report_wait_reason
                    ),
                )
            continuation = None
            if len(items) > query.limit:
                continuation = RunEventPosition(
                    namespace=namespace,
                    run=run_id,
                    limit=query.limit,
                    ceiling=items[0].id.removeprefix("event_")
                    if position is None
                    else position.ceiling,
                    after=items[query.limit - 1].id.removeprefix("event_"),
                ).encode()
            page = RunEventPage(
                graph=graph.name,
                graph_version_id="gv_" + graph.version_id,
                graph_version_number=graph.number,
                items=tuple(
                    event_debug_fields(
                        item, metadata.get(item.id.removeprefix("event_"))
                    )
                    for item in items[: query.limit]
                ),
                next_cursor=continuation,
                observed_at=observed_at,
            )
            content = page.model_dump_json().encode()
            if len(content) > PAGE_BYTES:
                details = ReadProjectionDetails(
                    reason="read_projection_too_large", run_id=run
                )
                return refusal(ApiErrorCode.CONFLICT, details), 0
        except (RunEventReadRejected, ValidationError):
            return refusal(ApiErrorCode.INTERNAL), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        return Response(content, media_type="application/json"), len(page.items)
