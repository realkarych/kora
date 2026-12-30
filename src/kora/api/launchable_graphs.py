import asyncio
import base64
import re
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from typing import Literal
from urllib.parse import parse_qsl

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.authentication import authenticate_route
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.graph_deployment_worker import PreparationReservation
from kora.api.graph_services import GraphServices
from kora.api.graph_topology import project_topology
from kora.api.responses import error_response
from kora.api.run_event_query import RAW_QUERY_BYTES, CanonicalId
from kora.api.run_event_route import READ_BUDGET, bounded_run_read, refusal
from kora.api.run_trigger_limits import START_PREPARATION
from kora.cel_eval.thread import Evaluator
from kora.db.connection import DatabaseSnapshotFailure, DatabaseSnapshotRejected
from kora.db.graph_catalog import (
    GRAPH_NAME,
    GraphEntry,
    InvalidGraphEntry,
    read_graph_entries,
)
from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    ObjectReader,
    TextBudget,
)
from kora.db.namespace_reads import granted_namespace_id
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.engine.graph_execution_contract import check_detached_execution_contract
from kora.engine.graph_parameters import parameter_schema_text
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import AcquiredGraphSnapshot, acquire_graph_snapshot
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import GraphVersionDigests, GraphVersionPin
from kora.engine.start_facts import declares_agent_secrets
from kora.ir.contracts import permits_parameter_object
from kora.ir.deployment_checks import (
    DeploymentSelection,
    approval_installation_findings,
    installation_findings,
)
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope, WireRecord
from kora.models.graphs import GRAPH_VERSION_PREFIX, OpaqueObject
from kora.models.launchable_graphs import (
    GRAPH_RESPONSE_BYTES,
    GraphName,
    GraphVersionQuery,
    LaunchableGraph,
    LaunchableGraphDetails,
    LaunchableGraphs,
    LaunchableGraphsQuery,
)
from kora.models.run_events import EventLimit
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Authenticator, Principal
from kora.protocols.time import Clock

MAX_VERSION_CHECKS = 10
RESPONSE_RESERVE_SECONDS = 0.25
FINISHED = CATALOG.register(
    EventSpec(
        "api.launchable_graphs.finished",
        COMPONENT,
        Level.DEBUG,
        "launchable graph read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


class GraphPosition(WireRecord):
    operation: Literal["launchable_graphs"] = "launchable_graphs"
    version: Literal[1] = 1
    namespace: CanonicalId
    limit: EventLimit
    after: GraphName

    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


def page_selector(raw: bytes, namespace: str) -> tuple[int, str | None]:
    if len(raw) > RAW_QUERY_BYTES:
        raise ValueError
    pairs = parse_qsl(
        raw.decode("ascii"),
        strict_parsing=True,
        keep_blank_values=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=2,
    )
    values = dict(pairs)
    limit = values.get("limit", "100")
    if len(pairs) != len(values) or not re.fullmatch(r"[1-9][0-9]{0,2}", limit):
        raise ValueError
    query = LaunchableGraphsQuery.model_validate({**values, "limit": int(limit)})
    cursor = query.cursor
    if cursor is None:
        return query.limit, None
    data = base64.b64decode(
        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
    )
    position = GraphPosition.model_validate_json(data)
    if (
        position.namespace != namespace
        or position.limit != query.limit
        or position.encode() != cursor
    ):
        raise ValueError
    return query.limit, position.after


def version_selector(raw: bytes) -> str | None:
    if not raw:
        return None
    if len(raw) > RAW_QUERY_BYTES:
        raise ValueError
    pairs = parse_qsl(
        raw.decode("ascii"),
        strict_parsing=True,
        keep_blank_values=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=1,
    )
    query = GraphVersionQuery.model_validate(dict(pairs))
    return query.graph_version.removeprefix(GRAPH_VERSION_PREFIX)


def page_entries(
    entries: tuple[GraphEntry, ...], deadline: float, clock: Callable[[], float]
) -> Iterator[GraphEntry]:
    checked = 0
    longest = 0.0
    for entry in entries:
        if checked == MAX_VERSION_CHECKS:
            break
        if entry.version is None:
            yield entry
            continue
        started = clock()
        if checked and started + longest >= deadline:
            break
        yield entry
        checked += 1
        longest = max(longest, clock() - started)


@dataclass(frozen=True, slots=True, repr=False)
class CheckedDetails:
    content: bytes
    digests: GraphVersionDigests
    canonical_ir: str


async def describe(
    selection: DeploymentSelection,
    ns: str,
    row: LaunchableGraph,
    scope: GraphResourceScope,
    snapshot: AcquiredGraphSnapshot,
    _: Evaluator,
    *,
    topology: bool = False,
) -> CheckedDetails | ApiErrorCode:
    START_PREPARATION.admit()
    limits = START_PREPARATION.snapshot.graph
    graph = snapshot.graph
    try:
        pin = GraphVersionPin(
            scope.graph_id, scope.version_id, graph.digests[1].decode(graph.encoding)
        )
        checked = check_detached_execution_contract(
            graph, pin, scope, snapshot.physical, snapshot.owners, limits=limits
        )
        document = read_document(
            checked.canonical_ir, TextBudget(limits.resources.logical.ir_bytes)
        )
        if (document.graph.namespace, document.graph.id) != (ns, row.graph):
            return ApiErrorCode.INTERNAL
        if (
            checked.parameter_evaluation is None
            or declares_agent_secrets(document)
            or not installation_findings(document, selection).valid
            or not approval_installation_findings(
                document, reads_heads=selection.reads_heads
            ).valid
        ):
            return ApiErrorCode.NOT_FOUND
        schema = parameter_schema_text(document, TextBudget(GRAPH_RESPONSE_BYTES))
        params = ObjectReader(schema).object()
        if not permits_parameter_object(params):
            return ApiErrorCode.NOT_FOUND
        details = (
            project_topology(row, document.graph)
            if topology
            else LaunchableGraphDetails(
                graph=row.graph,
                graph_version_id=row.graph_version_id,
                number=row.number,
                params_schema=OpaqueObject(params),
            )
        )
        content = details.model_dump_json().encode()
        if len(content) > GRAPH_RESPONSE_BYTES:
            return ApiErrorCode.CONFLICT
        digests = GraphVersionDigests(
            graph.digests[0].decode(graph.encoding),
            pin.execution_contract_digest,
            graph.digests[2].decode(graph.encoding),
        )
        return CheckedDetails(content, digests, checked.canonical_ir)
    except GraphValueRejected as error:
        if error.reason is GraphValueFailure.BUDGET:
            return ApiErrorCode.CONFLICT
        return ApiErrorCode.INTERNAL
    except (UnicodeError, ValidationError):
        return ApiErrorCode.INTERNAL


@dataclass(frozen=True, slots=True)
class LaunchableGraphsRoute:
    services: GraphServices
    authenticator: Authenticator
    clock: Clock
    recorded_panels: (
        Callable[[str, str, str, str], Literal["evaluations", "experiments"] | None]
        | None
    ) = None

    async def page(self, ns: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.read, ns, None, request), max_body=0
        )

    async def details(self, ns: str, graph: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.read, ns, graph, request), max_body=0
        )

    async def topology(self, ns: str, graph: str, request: Request) -> Response:
        return await bounded_run_read(
            request,
            FINISHED,
            partial(self.read, ns, graph, request, topology=True),
            max_body=0,
        )

    async def refresh_authority(
        self, request: Request, previous: Principal
    ) -> Principal | Response:
        exchange = current_exchange()
        if (authorize := exchange.authorize_run_read) is not None:
            if (rejected := await authorize()) is not None:
                return rejected
            authority = exchange.principal
        else:
            authority = await authenticate_route(
                request, self.authenticator, self.clock, "user", current_authority=True
            )
            if isinstance(authority, ApiErrorEnvelope):
                return error_response(authority, method=request.method)
        if (
            authority is None
            or authority.owner != previous.owner
            or authority.token_id != previous.token_id
        ):
            return refusal(ApiErrorCode.FORBIDDEN)
        exchange.principal = authority
        return authority

    async def read(
        self,
        ns: str,
        name: str | None,
        request: Request,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
        *,
        topology: bool = False,
    ) -> tuple[Response, int]:
        principal = current_exchange().principal
        if principal is None:
            raise RuntimeError("a personal principal is required")
        try:
            snapshot_deadline = deadline - RESPONSE_RESERVE_SECONDS
            raw = request.scope.get("query_string", b"")
            denied = (
                ApiErrorCode.NOT_FOUND
                if name is not None and (raw or topology)
                else ApiErrorCode.FORBIDDEN
            )
            async with AsyncExitStack() as stack:
                connection = await stack.enter_async_context(
                    self.services.database.read_snapshot(deadline=snapshot_deadline)
                )
                namespace = await granted_namespace_id(
                    connection,
                    ns,
                    authorized_namespace_ids(principal, NamespaceOperation.READ),
                )
                if namespace is None:
                    return refusal(denied), 0
                scoped.set()
                version_id = None
                try:
                    if name is None:
                        limit, after = page_selector(raw, namespace)
                    else:
                        GRAPH_NAME.validate_python(name)
                        version_id = version_selector(raw)
                        if topology and version_id is None:
                            raise ValueError
                        limit, after = 1, None
                except ValueError:
                    return refusal(ApiErrorCode.VALIDATION), 0
                preparer = self.services.preparer
                reopen = not body.done() or preparer.read_would_wait
                if reopen:
                    await stack.aclose()
                async with asyncio.timeout_at(snapshot_deadline):
                    if not await body:
                        return refusal(ApiErrorCode.VALIDATION), 0
                reservation = await stack.enter_async_context(
                    preparer.reserve(read_deadline=snapshot_deadline)
                )
                if reservation is None:
                    return refusal(ApiErrorCode.UNAVAILABLE), 0
                if reopen:
                    async with asyncio.timeout_at(snapshot_deadline):
                        refreshed = await self.refresh_authority(request, principal)
                    if isinstance(refreshed, Response):
                        return refreshed, 0
                    principal = refreshed
                    connection = await stack.enter_async_context(
                        self.services.database.read_snapshot(deadline=snapshot_deadline)
                    )
                    current = await granted_namespace_id(
                        connection,
                        ns,
                        authorized_namespace_ids(principal, NamespaceOperation.READ),
                    )
                    if current != namespace:
                        return refusal(denied), 0
                entries = await read_graph_entries(
                    connection,
                    namespace,
                    name=name,
                    after=after,
                    limit=limit + 1,
                    version_id=version_id,
                    include_retired=version_id is not None,
                )
                items: list[LaunchableGraph] = []
                examined = 0
                for entry in page_entries(
                    entries[:limit], snapshot_deadline, asyncio.get_running_loop().time
                ):
                    examined += 1
                    if entry.version is None:
                        continue
                    row = LaunchableGraph(
                        graph=entry.name,
                        graph_version_id=GRAPH_VERSION_PREFIX
                        + entry.version.version_id,
                        number=entry.version.number,
                    )
                    scope = GraphResourceScope(
                        namespace, entry.graph_id, entry.version.version_id
                    )
                    details = await self.checked_details(
                        reservation, connection, ns, scope, row, topology=topology
                    )
                    if details is ApiErrorCode.NOT_FOUND:
                        continue
                    if details is ApiErrorCode.CONFLICT:
                        return refusal(details, READ_BUDGET), 0
                    if isinstance(details, ApiErrorCode):
                        return refusal(details), 0
                    if name is not None:
                        response = self._details_response(
                            entry, details, principal, namespace, topology=topology
                        )
                        return response, 1
                    items.append(row)
                    del details
            if name is not None:
                return refusal(ApiErrorCode.NOT_FOUND), 0
            cursor = None
            if len(entries) > examined:
                cursor = GraphPosition(
                    namespace=namespace, limit=limit, after=entries[examined - 1].name
                ).encode()
            page = LaunchableGraphs(items=tuple(items), next_cursor=cursor)
            return Response(page.model_dump_json(), media_type="application/json"), len(
                items
            )
        except TimeoutError:
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except GraphValueRejected as error:
            if error.reason is GraphValueFailure.BUDGET:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.INTERNAL), 0
        except (InvalidGraphEntry, ValidationError):
            return refusal(ApiErrorCode.INTERNAL), 0

    def _details_response(
        self,
        entry: GraphEntry,
        details: CheckedDetails,
        principal: Principal,
        namespace: str,
        *,
        topology: bool,
    ) -> Response:
        response = Response(details.content, media_type="application/json")
        if topology or current_exchange().authorize_run_read is None:
            return response
        if entry.retired:
            response.headers["X-Kora-Start"] = "unavailable"
            return response
        if self.recorded_panels:
            panels = self.recorded_panels(
                namespace, entry.graph_id, entry.name, details.canonical_ir
            )
            if panels is not None:
                response.headers["X-Kora-Evaluations"] = "recorded"
            if panels == "experiments":
                response.headers["X-Kora-Experiments"] = "recorded"
        response.headers["X-Kora-Start"] = (
            "request"
            if permits(principal, namespace, NamespaceOperation.START)
            else "denied"
        )
        return response

    async def checked_details(
        self,
        reservation: PreparationReservation,
        connection: AsyncConnection,
        ns: str,
        scope: GraphResourceScope,
        row: LaunchableGraph,
        *,
        topology: bool = False,
    ) -> CheckedDetails | ApiErrorCode:
        snapshot = await acquire_graph_snapshot(
            connection, scope, START_PREPARATION.snapshot
        )
        return await reservation.run(
            partial(
                describe,
                self.services.selection,
                ns,
                row,
                scope,
                snapshot,
                topology=topology,
            )
        )
