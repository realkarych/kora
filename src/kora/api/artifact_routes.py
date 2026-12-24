import asyncio
import base64
import re
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Literal
from urllib.parse import parse_qsl

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.errors import MESSAGES
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.responses import error_response
from kora.api.run_event_query import CanonicalId
from kora.api.run_event_route import (
    NODE_PATH,
    READ_BUDGET,
    bounded_run_read,
)
from kora.db.artifact_reads import (
    ArtifactDetailRecord,
    ArtifactReadRefused,
    ArtifactReadTooLarge,
    ArtifactSummaryRecord,
    LineageEdgeRecord,
    artifact_run_scope,
    artifact_scope,
    read_artifact_detail,
    read_artifact_lineage_page,
    read_artifact_page,
    run_artifact_scope,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.namespace_reads import granted_namespace_id
from kora.db.retention import RetentionSnapshotError
from kora.db.retention_reads import PayloadRetention, read_payload_retentions
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.models.artifacts import (
    ARTIFACT_DEFAULT_LIMIT,
    ARTIFACT_DETAIL_BYTES,
    ARTIFACT_PAGE_BYTES,
    ArtifactDetail,
    ArtifactLimit,
    ArtifactName,
    ArtifactPage,
    ArtifactsQuery,
    ArtifactSummary,
    LineageDirection,
    LineageEdge,
    LineagePage,
    LineageQuery,
)
from kora.models.errors import (
    ApiError,
    ApiErrorCode,
    ApiErrorEnvelope,
    ConflictDetails,
    EmptyDetails,
    ReadProjectionDetails,
    WireRecord,
)
from kora.models.run_events import CURSOR_BYTES, ULID_PATTERN
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.time import Clock, SystemClock

NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}
RAW_ARTIFACT_QUERY_BYTES: int = 3 * (
    CURSOR_BYTES + len("direction=downstream&limit=100&cursor=")
)
_LIMIT_PATTERN = re.compile(r"[1-9][0-9]{0,2}")
_RUN_PATTERN = re.compile(f"^run_{ULID_PATTERN}$")
_ARTIFACT_PATTERN = re.compile(f"^art_{ULID_PATTERN}$")

RUN_ARTIFACTS_FINISHED = CATALOG.register(
    EventSpec(
        "api.run_artifacts.finished",
        COMPONENT,
        Level.DEBUG,
        "run artifact metadata read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)
ARTIFACT_DETAIL_FINISHED = CATALOG.register(
    EventSpec(
        "api.artifact_detail.finished",
        COMPONENT,
        Level.DEBUG,
        "artifact detail read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)
ARTIFACT_LINEAGE_FINISHED = CATALOG.register(
    EventSpec(
        "api.artifact_lineage.finished",
        COMPONENT,
        Level.DEBUG,
        "artifact lineage read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


class _EncodedCursor(WireRecord):
    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


class ArtifactListPosition(_EncodedCursor):
    version: Literal[1] = 1
    operation: Literal["run_artifacts"] = "run_artifacts"
    order: Literal["id_asc"] = "id_asc"
    namespace: CanonicalId
    run: CanonicalId
    limit: ArtifactLimit
    after: CanonicalId


class ArtifactLineagePosition(_EncodedCursor):
    version: Literal[1] = 1
    operation: Literal["artifact_lineage"] = "artifact_lineage"
    order: Literal["input_peer_asc"] = "input_peer_asc"
    namespace: CanonicalId
    artifact: CanonicalId
    direction: LineageDirection
    limit: ArtifactLimit
    after_input_name: ArtifactName
    after_peer_id: CanonicalId


def _refusal(
    code: ApiErrorCode,
    details: ConflictDetails | ReadProjectionDetails | None = None,
    *,
    message: str | None = None,
) -> Response:
    resolved_message = message if message is not None else MESSAGES[code]
    if message is None and details is not None:
        if isinstance(details, ReadProjectionDetails):
            resolved_message = "The artifact projection exceeded the read limit."
        else:
            resolved_message = "Reduce the page limit and retry."
    error = ApiError(
        code=code,
        message=resolved_message,
        retryable=code is ApiErrorCode.UNAVAILABLE,
        details=details or EmptyDetails(),
        request_id=current_exchange().request_id,
    )
    return error_response(ApiErrorEnvelope(error=error), method="GET")


def _parse_query_pairs(raw: bytes, max_fields: int) -> dict[str, str]:
    if len(raw) > RAW_ARTIFACT_QUERY_BYTES:
        raise ValueError("query string exceeds limit")
    if not raw:
        return {}
    pairs = parse_qsl(
        raw.decode("ascii"),
        keep_blank_values=True,
        strict_parsing=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=max_fields,
    )
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate query parameter")
    return values


def _parse_limit(values: dict[str, str]) -> int:
    raw_limit = values.get("limit", str(ARTIFACT_DEFAULT_LIMIT))
    if _LIMIT_PATTERN.fullmatch(raw_limit) is None:
        raise ValueError("invalid limit")
    return int(raw_limit)


def parse_artifacts_query(raw: bytes) -> ArtifactsQuery:
    """Parse and validate query parameters for listing run artifacts."""
    values = _parse_query_pairs(raw, max_fields=2)
    if values.keys() - ArtifactsQuery.model_fields.keys():
        raise ValueError("unexpected query parameter")
    return ArtifactsQuery(limit=_parse_limit(values), cursor=values.get("cursor"))


def parse_lineage_query(raw: bytes) -> LineageQuery:
    """Parse and validate query parameters for artifact lineage traversal."""
    values = _parse_query_pairs(raw, max_fields=3)
    if values.keys() - LineageQuery.model_fields.keys():
        raise ValueError("unexpected query parameter")
    direction = values.get("direction")
    if direction not in ("upstream", "downstream"):
        raise ValueError("invalid lineage direction")
    return LineageQuery(
        direction=direction,
        limit=_parse_limit(values),
        cursor=values.get("cursor"),
    )


def _decode_cursor_bytes(cursor: str) -> bytes:
    return base64.b64decode(
        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
    )


def decode_artifact_list_position(
    query: ArtifactsQuery, namespace_id: str, run_id: str
) -> ArtifactListPosition | None:
    """Decode and scope-verify a run artifact list pagination cursor."""
    cursor = query.cursor
    if cursor is None:
        return None
    position = ArtifactListPosition.model_validate_json(_decode_cursor_bytes(cursor))
    if (
        position.namespace != namespace_id
        or position.run != run_id
        or position.limit != query.limit
        or position.encode() != cursor
    ):
        raise ValueError("invalid artifact list cursor")
    return position


def decode_lineage_position(
    query: LineageQuery, namespace_id: str, artifact_id: str
) -> ArtifactLineagePosition | None:
    """Decode and scope-verify an artifact lineage pagination cursor."""
    cursor = query.cursor
    if cursor is None:
        return None
    position = ArtifactLineagePosition.model_validate_json(_decode_cursor_bytes(cursor))
    if (
        position.namespace != namespace_id
        or position.artifact != artifact_id
        or position.direction != query.direction
        or position.limit != query.limit
        or position.encode() != cursor
    ):
        raise ValueError("invalid lineage cursor")
    return position


def _public_id(prefix: str, value: str | None) -> str | None:
    return None if value is None else prefix + value


def _summary_model(
    record: ArtifactSummaryRecord, policy: PayloadRetention | None, now: datetime
) -> ArtifactSummary:
    state = record.payload_state
    if state == "present" and policy and policy.artifact_expired(record.type_name, now):
        state = "expired"
    try:
        path = (
            NODE_PATH.validate_python(record.node_path)
            if record.node_path is not None
            else None
        )
    except ValidationError:
        path = None
    return ArtifactSummary.model_validate(
        {
            "id": "art_" + record.id,
            "run_id": "run_" + record.run_id,
            "node_instance_id": "node_" + record.node_instance_id,
            "node_path": path,
            "attempt_id": _public_id("att_", record.attempt_id),
            "output_name": record.output_name,
            "type_name": record.type_name,
            "contract_digest": record.contract_digest,
            "digest": record.digest,
            "payload_digest": record.payload_digest,
            "size": record.size,
            "status": record.status,
            "payload_state": state,
            "worker_id": record.worker_id,
            "image_digest": record.image_digest,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }
    )


def _detail_model(
    record: ArtifactDetailRecord,
    policy: PayloadRetention | None,
    now: datetime,
    permitted: bool,
) -> ArtifactDetail:
    summary = _summary_model(record.summary, policy, now)
    visible = permitted and summary.payload_state == "present"
    return ArtifactDetail.model_validate(
        {
            **summary.model_dump(),
            "validation_result": record.validation_result,
            "digest_selection": record.digest_selection,
            "preview_source": record.preview_source if visible else None,
            "preview": record.preview if visible else None,
            "preview_truncated": visible and record.preview_truncated,
            "preview_redacted": not permitted,
        }
    )


def _edge_model(
    record: LineageEdgeRecord, policy: PayloadRetention | None, now: datetime
) -> LineageEdge:
    return LineageEdge.model_validate(
        {
            "artifact_version_id": "art_" + record.artifact_version_id,
            "input_name": record.input_name,
            "consumed_artifact_version_id": "art_"
            + record.consumed_artifact_version_id,
            "relation": record.relation,
            "artifact": _summary_model(record.artifact, policy, now).model_dump(),
            "created_at": record.created_at,
        }
    )


async def _authorize_namespace(connection: AsyncConnection, ns: str) -> str | Response:
    principal = current_exchange().principal
    if principal is None:
        raise RuntimeError("An authenticated user is required.")
    namespace_id = await granted_namespace_id(
        connection, ns, authorized_namespace_ids(principal, NamespaceOperation.READ)
    )
    if namespace_id is None:
        return _refusal(ApiErrorCode.FORBIDDEN)
    return namespace_id


def _projection_too_large(identifier: str) -> Response:
    return _refusal(
        ApiErrorCode.CONFLICT,
        ReadProjectionDetails(reason="read_projection_too_large", run_id=identifier),
    )


def _json_response(content: bytes) -> Response:
    return Response(content, media_type="application/json", headers=NO_STORE_HEADERS)


def _database_error(error: DatabaseSnapshotRejected) -> Response:
    if error.reason is DatabaseSnapshotFailure.DEADLINE:
        return _refusal(ApiErrorCode.CONFLICT, READ_BUDGET)
    return _refusal(ApiErrorCode.UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class RunArtifactsRoute:
    """HTTP handler for GET /api/v1/namespaces/{ns}/runs/{run}/artifacts."""

    database: Database
    clock: Clock

    async def __call__(self, ns: str, run: str, request: Request) -> Response:
        return await bounded_run_read(
            request, RUN_ARTIFACTS_FINISHED, partial(self.page, ns, run, request)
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
                namespace = await _authorize_namespace(connection, ns)
                if isinstance(namespace, Response):
                    return namespace, 0
                if _RUN_PATTERN.fullmatch(run) is None:
                    return _refusal(ApiErrorCode.VALIDATION), 0
                run_id = run[4:]
                if not await run_artifact_scope(connection, namespace, run_id):
                    return _refusal(ApiErrorCode.NOT_FOUND), 0
                scoped.set()
                if body.done() and not body.result():
                    return _refusal(ApiErrorCode.VALIDATION), 0
                try:
                    query = parse_artifacts_query(
                        request.scope.get("query_string", b"")
                    )
                    position = decode_artifact_list_position(query, namespace, run_id)
                except (ValueError, ValidationError):
                    return _refusal(ApiErrorCode.VALIDATION), 0
                policies = await read_payload_retentions(
                    connection, namespace, {run_id}
                )
                records = await read_artifact_page(
                    connection,
                    namespace,
                    run_id,
                    after_id=None if position is None else position.after,
                    limit=query.limit,
                )
            observed_at = self.clock.now()
            items = tuple(
                _summary_model(record, policies.get(run_id), observed_at)
                for record in records
            )
            continuation = None
            if len(items) > query.limit:
                continuation = ArtifactListPosition(
                    namespace=namespace,
                    run=run_id,
                    limit=query.limit,
                    after=records[query.limit - 1].id,
                ).encode()
            page = ArtifactPage(
                items=items[: query.limit],
                next_cursor=continuation,
                observed_at=observed_at,
            )
            content = page.model_dump_json().encode()
            if len(content) > ARTIFACT_PAGE_BYTES:
                return _projection_too_large(run), 0
        except ArtifactReadTooLarge:
            return _projection_too_large(run), 0
        except RetentionSnapshotError:
            return _refusal(ApiErrorCode.UNAVAILABLE), 0
        except (ArtifactReadRefused, ValidationError):
            return _refusal(ApiErrorCode.INTERNAL), 0
        except DatabaseSnapshotRejected as error:
            return _database_error(error), 0
        return _json_response(content), len(page.items)


@dataclass(frozen=True, slots=True)
class ArtifactDetailRoute:
    """HTTP handler for GET /api/v1/namespaces/{ns}/artifacts/{art}."""

    database: Database
    clock: Clock = field(default_factory=SystemClock)

    async def __call__(self, ns: str, art: str, request: Request) -> Response:
        return await bounded_run_read(
            request, ARTIFACT_DETAIL_FINISHED, partial(self.detail, ns, art, request)
        )

    async def detail(
        self,
        ns: str,
        art: str,
        request: Request,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        run_public_id: str | None = None
        try:
            principal = current_exchange().principal
            if principal is None:
                raise RuntimeError("An authenticated user is required.")
            async with self.database.read_snapshot(deadline=deadline) as connection:
                namespace = await _authorize_namespace(connection, ns)
                if isinstance(namespace, Response):
                    return namespace, 0
                if _ARTIFACT_PATTERN.fullmatch(art) is None:
                    return _refusal(ApiErrorCode.VALIDATION), 0
                artifact_id = art[4:]
                scope = await artifact_scope(connection, namespace, artifact_id)
                if scope is None:
                    return _refusal(ApiErrorCode.NOT_FOUND), 0
                raw_run_id, type_name = scope
                run_public_id = "run_" + raw_run_id
                scoped.set()
                if request.scope.get("query_string") or (
                    body.done() and not body.result()
                ):
                    return _refusal(ApiErrorCode.VALIDATION), 0
                permitted = permits(principal, namespace, NamespaceOperation.RESULT)
                policies = await read_payload_retentions(
                    connection, namespace, {raw_run_id}
                )
                policy = policies.get(raw_run_id)
                record = await read_artifact_detail(
                    connection,
                    namespace,
                    artifact_id,
                    include_preview=permitted
                    and (
                        policy is None
                        or not policy.artifact_expired(type_name, self.clock.now())
                    ),
                )
            if record is None:
                return _refusal(ApiErrorCode.NOT_FOUND), 0
            async with asyncio.timeout_at(deadline):
                if not await body:
                    return _refusal(ApiErrorCode.VALIDATION), 0
            detail = _detail_model(record, policy, self.clock.now(), permitted)
            content = detail.model_dump_json().encode()
            if len(content) > ARTIFACT_DETAIL_BYTES:
                return _projection_too_large(detail.run_id), 0
        except TimeoutError:
            return _refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except ArtifactReadTooLarge:
            if run_public_id is None:
                return _refusal(ApiErrorCode.INTERNAL), 0
            return _projection_too_large(run_public_id), 0
        except RetentionSnapshotError:
            return _refusal(ApiErrorCode.UNAVAILABLE), 0
        except (ArtifactReadRefused, ValidationError):
            return _refusal(ApiErrorCode.INTERNAL), 0
        except DatabaseSnapshotRejected as error:
            return _database_error(error), 0
        return _json_response(content), 1


@dataclass(frozen=True, slots=True)
class ArtifactLineageRoute:
    """HTTP handler for GET /api/v1/namespaces/{ns}/artifacts/{art}/lineage."""

    database: Database
    clock: Clock

    async def __call__(self, ns: str, art: str, request: Request) -> Response:
        return await bounded_run_read(
            request, ARTIFACT_LINEAGE_FINISHED, partial(self.lineage, ns, art, request)
        )

    async def lineage(
        self,
        ns: str,
        art: str,
        request: Request,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        run_public_id: str | None = None
        try:
            async with self.database.read_snapshot(deadline=deadline) as connection:
                namespace = await _authorize_namespace(connection, ns)
                if isinstance(namespace, Response):
                    return namespace, 0
                if _ARTIFACT_PATTERN.fullmatch(art) is None:
                    return _refusal(ApiErrorCode.VALIDATION), 0
                artifact_id = art[4:]
                raw_run_id = await artifact_run_scope(
                    connection, namespace, artifact_id
                )
                if raw_run_id is None:
                    return _refusal(ApiErrorCode.NOT_FOUND), 0
                run_public_id = "run_" + raw_run_id
                scoped.set()
                if body.done() and not body.result():
                    return _refusal(ApiErrorCode.VALIDATION), 0
                try:
                    query = parse_lineage_query(request.scope.get("query_string", b""))
                    position = decode_lineage_position(query, namespace, artifact_id)
                except (ValueError, ValidationError):
                    return _refusal(ApiErrorCode.VALIDATION), 0
                records = await read_artifact_lineage_page(
                    connection,
                    namespace,
                    artifact_id,
                    query.direction,
                    after_input_name=(
                        None if position is None else position.after_input_name
                    ),
                    after_peer_id=None if position is None else position.after_peer_id,
                    limit=query.limit,
                )
                if records is None:
                    return _refusal(ApiErrorCode.NOT_FOUND), 0
                policies = await read_payload_retentions(
                    connection, namespace, {edge.artifact.run_id for edge in records}
                )
            observed_at = self.clock.now()
            items = tuple(
                _edge_model(record, policies.get(record.artifact.run_id), observed_at)
                for record in records
            )
            continuation = None
            if len(items) > query.limit:
                last = records[query.limit - 1]
                peer_id = (
                    last.consumed_artifact_version_id
                    if query.direction == "upstream"
                    else last.artifact_version_id
                )
                continuation = ArtifactLineagePosition(
                    namespace=namespace,
                    artifact=artifact_id,
                    direction=query.direction,
                    limit=query.limit,
                    after_input_name=last.input_name,
                    after_peer_id=peer_id,
                ).encode()
            page = LineagePage(
                artifact_id=art,
                direction=query.direction,
                items=items[: query.limit],
                next_cursor=continuation,
                observed_at=observed_at,
            )
            content = page.model_dump_json().encode()
            if len(content) > ARTIFACT_PAGE_BYTES:
                return _projection_too_large(run_public_id), 0
        except ArtifactReadTooLarge:
            if run_public_id is None:
                return _refusal(ApiErrorCode.INTERNAL), 0
            return _projection_too_large(run_public_id), 0
        except RetentionSnapshotError:
            return _refusal(ApiErrorCode.UNAVAILABLE), 0
        except (ArtifactReadRefused, ValidationError):
            return _refusal(ApiErrorCode.INTERNAL), 0
        except DatabaseSnapshotRejected as error:
            return _database_error(error), 0
        return _json_response(content), len(page.items)
