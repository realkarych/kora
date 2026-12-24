from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import (
    CTE,
    FromClause,
    Text,
    and_,
    case,
    or_,
    select,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from kora.db.cost_reads import (
    JSON_TRANSPORT_MULTIPLIER,
    JSON_TRANSPORT_OVERHEAD,
    bounded_text,
    byte_size,
    first_mapping,
    payload_projection,
    scalar_projection,
)
from kora.db.tables import artifact_lineage, artifact_version, node_instance, run
from kora.db.types import (
    JsonValue,
    ValueRejected,
    canonical_json,
    normalise_timestamp,
    parse_json,
)
from kora.ir.json import CanonicalBudget, JsonShapeError, parse_value

MAX_ARTIFACT_PAGE_LIMIT: int = 100
METADATA_JSON_MAX_BYTES: int = 16_384
PREVIEW_MAX_BYTES: int = 16_384
ARTIFACT_JSON_MAX_DEPTH: int = 32
PUBLISHED_STATUS: str = "published"
TIMESTAMP_MAX_BYTES: int = 128

LineageDirection = Literal["upstream", "downstream"]
PreviewSource = Literal["inline", "derived_payload"]


class ArtifactReadRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("stored artifact value is unavailable or invalid")


class ArtifactReadTooLarge(ArtifactReadRefused):
    def __init__(self) -> None:
        super().__init__()


@dataclass(frozen=True, slots=True)
class ArtifactSummaryRecord:
    id: str
    run_id: str
    node_instance_id: str
    node_path: str | None
    attempt_id: str | None
    output_name: str
    type_name: str
    contract_digest: str
    digest: str
    payload_digest: str
    size: int
    status: str
    payload_state: str
    worker_id: str | None
    image_digest: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ArtifactDetailRecord:
    summary: ArtifactSummaryRecord
    validation_result: JsonValue
    digest_selection: JsonValue
    preview_source: PreviewSource | None
    preview: JsonValue | None
    preview_truncated: bool
    preview_redacted: bool


@dataclass(frozen=True, slots=True)
class LineageEdgeRecord:
    artifact_version_id: str
    input_name: str
    consumed_artifact_version_id: str
    relation: str
    artifact: ArtifactSummaryRecord
    created_at: datetime


def _page_limit(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_ARTIFACT_PAGE_LIMIT:
        raise ValueError("invalid artifact page limit")
    return limit


def _required_text(value: object) -> str:
    if type(value) is not str:
        raise ArtifactReadRefused()
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ArtifactReadRefused()
    return value


def _required_size(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ArtifactReadRefused()
    return value


def _stored_timestamp(value: object) -> datetime:
    raw = _required_text(value)
    try:
        return normalise_timestamp(datetime.fromisoformat(raw))
    except (ValueError, ValueRejected) as error:
        raise ArtifactReadRefused() from error


def _admit_columns(row: RowMapping, keys: Sequence[str]) -> None:
    for key in keys:
        if row[f"{key}_bytes"] is not None and row[key] is None:
            raise ArtifactReadTooLarge()


def _decode_bounded_json(
    raw: object, byte_count: object, maximum: int, *, truncate_on_limit: bool
) -> tuple[JsonValue, bool]:
    if byte_count is None:
        return None, False
    if raw is None:
        if truncate_on_limit:
            return None, True
        raise ArtifactReadTooLarge()
    if type(raw) is not str:
        raise ArtifactReadRefused()
    try:
        decoded = parse_json(raw)
        if len(canonical_json(decoded).encode("utf-8")) > maximum:
            if truncate_on_limit:
                return None, True
            raise ArtifactReadTooLarge()
        parse_value(decoded, ARTIFACT_JSON_MAX_DEPTH, 1, CanonicalBudget(maximum))
        return decoded, False
    except ArtifactReadRefused:
        raise
    except JsonShapeError as error:
        if truncate_on_limit and error.rule in ("json_size", "json_depth"):
            return None, True
        if error.rule == "json_size":
            raise ArtifactReadTooLarge() from error
        raise ArtifactReadRefused() from error
    except (ValueError, RecursionError, UnicodeError) as error:
        raise ArtifactReadRefused() from error


_SUMMARY_TEXT_FIELDS: tuple[str, ...] = (
    "id",
    "run_id",
    "node_instance_id",
    "attempt_id",
    "output_name",
    "type_name",
    "contract_digest",
    "digest",
    "payload_digest",
    "status",
    "payload_state",
    "worker_id",
    "image_digest",
)

_SUMMARY_SCALAR_KEYS: tuple[str, ...] = (
    *_SUMMARY_TEXT_FIELDS,
    "created_at",
    "updated_at",
)


def _producer(source: FromClause) -> ColumnElement[bool]:
    return and_(
        node_instance.c.id == source.c.node_instance_id,
        node_instance.c.run_id == source.c.run_id,
    )


def _summary_projection(
    connection: AsyncConnection, source: FromClause, *, prefix: str = ""
) -> list[ColumnElement[object] | ColumnElement[str] | ColumnElement[int]]:
    columns: list[ColumnElement[object] | ColumnElement[str] | ColumnElement[int]] = []
    for name in _SUMMARY_TEXT_FIELDS:
        value, size = scalar_projection(connection, source.c[name])
        columns.append(value.label(f"{prefix}{name}"))
        columns.append(size.label(f"{prefix}{name}_bytes"))
    columns.append(
        bounded_text(connection, node_instance.c.node_path, 1024).label(
            f"{prefix}node_path"
        )
    )
    columns.append(source.c.size.label(f"{prefix}size"))
    for name in ("created_at", "updated_at"):
        value, size = payload_projection(
            connection, source.c[name], TIMESTAMP_MAX_BYTES
        )
        columns.append(value.label(f"{prefix}{name}"))
        columns.append(size.label(f"{prefix}{name}_bytes"))
    return columns


def _summary_from_row(row: RowMapping, *, prefix: str = "") -> ArtifactSummaryRecord:
    _admit_columns(row, tuple(f"{prefix}{name}" for name in _SUMMARY_SCALAR_KEYS))
    status = _required_text(row[f"{prefix}status"])
    if status != PUBLISHED_STATUS:
        raise ArtifactReadRefused()
    return ArtifactSummaryRecord(
        id=_required_text(row[f"{prefix}id"]),
        run_id=_required_text(row[f"{prefix}run_id"]),
        node_instance_id=_required_text(row[f"{prefix}node_instance_id"]),
        node_path=_optional_text(row[f"{prefix}node_path"]),
        attempt_id=_optional_text(row[f"{prefix}attempt_id"]),
        output_name=_required_text(row[f"{prefix}output_name"]),
        type_name=_required_text(row[f"{prefix}type_name"]),
        contract_digest=_required_text(row[f"{prefix}contract_digest"]),
        digest=_required_text(row[f"{prefix}digest"]),
        payload_digest=_required_text(row[f"{prefix}payload_digest"]),
        size=_required_size(row[f"{prefix}size"]),
        status=status,
        payload_state=_required_text(row[f"{prefix}payload_state"]),
        worker_id=_optional_text(row[f"{prefix}worker_id"]),
        image_digest=_optional_text(row[f"{prefix}image_digest"]),
        created_at=_stored_timestamp(row[f"{prefix}created_at"]),
        updated_at=_stored_timestamp(row[f"{prefix}updated_at"]),
    )


def _preview_sizes_cte(
    connection: AsyncConnection, namespace_id: str, artifact_id: str
) -> CTE:
    raw_inline_size = byte_size(connection, artifact_version.c.inline)
    raw_derived_size = byte_size(connection, artifact_version.c.derived_payload)
    return (
        select(
            artifact_version.c.id.label("preview_id"),
            raw_inline_size.label("inline_bytes"),
            case(
                (artifact_version.c.inline.is_(None), raw_derived_size),
                else_=None,
            ).label("derived_payload_bytes"),
        )
        .select_from(artifact_version.join(run, artifact_version.c.run_id == run.c.id))
        .where(
            run.c.namespace_id == namespace_id,
            artifact_version.c.id == artifact_id,
            artifact_version.c.status == PUBLISHED_STATUS,
            artifact_version.c.payload_state == "present",
        )
        .limit(1)
        .cte("artifact_preview_sizes")
        .prefix_with("MATERIALIZED")
    )


def _preview_projection(
    preview_sizes: CTE,
) -> list[ColumnElement[str] | ColumnElement[int]]:
    allowance = PREVIEW_MAX_BYTES * JSON_TRANSPORT_MULTIPLIER + JSON_TRANSPORT_OVERHEAD
    inline_text = case(
        (
            preview_sizes.c.inline_bytes <= allowance,
            sql_cast(artifact_version.c.inline, Text),
        ),
        else_=None,
    ).label("inline")
    derived_text = case(
        (
            and_(
                artifact_version.c.inline.is_(None),
                preview_sizes.c.derived_payload_bytes <= allowance,
            ),
            sql_cast(artifact_version.c.derived_payload, Text),
        ),
        else_=None,
    ).label("derived_payload")
    return [
        inline_text,
        preview_sizes.c.inline_bytes,
        derived_text,
        preview_sizes.c.derived_payload_bytes,
    ]


async def artifact_scope(
    connection: AsyncConnection, namespace_id: str, artifact_id: str
) -> tuple[str, str] | None:
    """Return the owning run and type of a published artifact in this namespace."""
    if "\x00" in artifact_id:
        raise ValueError("invalid artifact identifier")
    found = await first_mapping(
        connection,
        select(
            artifact_version.c.run_id,
            bounded_text(connection, artifact_version.c.type_name, 1024),
        )
        .select_from(artifact_version.join(run, artifact_version.c.run_id == run.c.id))
        .where(
            run.c.namespace_id == namespace_id,
            (
                run.c.idempotency_key.is_(None)
                | ~run.c.idempotency_key.startswith("experiment ")
            ),
            artifact_version.c.id == artifact_id,
            artifact_version.c.status == PUBLISHED_STATUS,
        )
        .limit(1),
    )
    if found is None:
        return None
    return _required_text(found["run_id"]), _required_text(found["type_name"])


async def artifact_run_scope(
    connection: AsyncConnection, namespace_id: str, artifact_id: str
) -> str | None:
    """Return owning run_id if artifact_id is published within namespace_id."""
    scope = await artifact_scope(connection, namespace_id, artifact_id)
    return None if scope is None else scope[0]


async def run_artifact_scope(
    connection: AsyncConnection, namespace_id: str, run_id: str
) -> bool:
    """Return whether run_id exists within namespace_id."""
    found = await connection.scalar(
        select(run.c.id)
        .where(
            run.c.namespace_id == namespace_id,
            (
                run.c.idempotency_key.is_(None)
                | ~run.c.idempotency_key.startswith("experiment ")
            ),
            run.c.id == run_id,
        )
        .limit(1)
    )
    return found is not None


async def read_artifact_page(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    after_id: str | None = None,
    limit: int = MAX_ARTIFACT_PAGE_LIMIT,
) -> tuple[ArtifactSummaryRecord, ...]:
    """Read a keyset-paginated page of published artifact summaries for a run."""
    take = _page_limit(limit) + 1
    statement = (
        select(*_summary_projection(connection, artifact_version))
        .select_from(
            artifact_version.join(run, artifact_version.c.run_id == run.c.id).outerjoin(
                node_instance, _producer(artifact_version)
            )
        )
        .where(
            run.c.namespace_id == namespace_id,
            artifact_version.c.run_id == run_id,
            artifact_version.c.status == PUBLISHED_STATUS,
        )
        .order_by(artifact_version.c.id.asc())
        .limit(take)
    )
    if after_id is not None:
        statement = statement.where(artifact_version.c.id > after_id)
    rows = (await connection.execute(statement)).mappings().all()
    return tuple(_summary_from_row(row) for row in rows)


async def read_artifact_detail(
    connection: AsyncConnection,
    namespace_id: str,
    artifact_id: str,
    *,
    include_preview: bool,
) -> ArtifactDetailRecord | None:
    """Read a published artifact detail with optional bounded preview."""
    projection: list[
        ColumnElement[object] | ColumnElement[str] | ColumnElement[int]
    ] = [
        *_summary_projection(connection, artifact_version),
        *payload_projection(
            connection, artifact_version.c.validation_result, METADATA_JSON_MAX_BYTES
        ),
        *payload_projection(
            connection, artifact_version.c.digest_selection, METADATA_JSON_MAX_BYTES
        ),
    ]
    source: FromClause = artifact_version.join(
        run, artifact_version.c.run_id == run.c.id
    ).outerjoin(node_instance, _producer(artifact_version))
    if include_preview:
        preview_sizes = _preview_sizes_cte(connection, namespace_id, artifact_id)
        source = source.outerjoin(
            preview_sizes, artifact_version.c.id == preview_sizes.c.preview_id
        )
        projection.extend(_preview_projection(preview_sizes))
    row = await first_mapping(
        connection,
        select(*projection)
        .select_from(source)
        .where(
            run.c.namespace_id == namespace_id,
            artifact_version.c.id == artifact_id,
            artifact_version.c.status == PUBLISHED_STATUS,
        )
        .limit(1),
    )
    if row is None:
        return None
    summary = _summary_from_row(row)
    validation_result, _ = _decode_bounded_json(
        row["validation_result"],
        row["validation_result_bytes"],
        METADATA_JSON_MAX_BYTES,
        truncate_on_limit=False,
    )
    digest_selection, _ = _decode_bounded_json(
        row["digest_selection"],
        row["digest_selection_bytes"],
        METADATA_JSON_MAX_BYTES,
        truncate_on_limit=False,
    )
    if not include_preview:
        return ArtifactDetailRecord(
            summary=summary,
            validation_result=validation_result,
            digest_selection=digest_selection,
            preview_source=None,
            preview=None,
            preview_truncated=False,
            preview_redacted=True,
        )
    preview_source: PreviewSource | None = None
    preview: JsonValue = None
    preview_truncated = False
    if row["inline_bytes"] is not None:
        preview_source = "inline"
        preview, preview_truncated = _decode_bounded_json(
            row["inline"],
            row["inline_bytes"],
            PREVIEW_MAX_BYTES,
            truncate_on_limit=True,
        )
    elif row["derived_payload_bytes"] is not None:
        preview_source = "derived_payload"
        preview, preview_truncated = _decode_bounded_json(
            row["derived_payload"],
            row["derived_payload_bytes"],
            PREVIEW_MAX_BYTES,
            truncate_on_limit=True,
        )
    return ArtifactDetailRecord(
        summary=summary,
        validation_result=validation_result,
        digest_selection=digest_selection,
        preview_source=preview_source,
        preview=preview,
        preview_truncated=preview_truncated,
        preview_redacted=False,
    )


async def read_artifact_lineage_page(
    connection: AsyncConnection,
    namespace_id: str,
    artifact_id: str,
    direction: LineageDirection,
    after_input_name: str | None = None,
    after_peer_id: str | None = None,
    limit: int = MAX_ARTIFACT_PAGE_LIMIT,
) -> tuple[LineageEdgeRecord, ...] | None:
    """Read keyset-paginated lineage edges for published artifacts in namespace_id."""
    take = _page_limit(limit) + 1
    if (after_input_name is None) != (after_peer_id is None):
        raise ValueError("invalid lineage cursor pair")
    if (
        "\x00" in artifact_id
        or (after_input_name is not None and "\x00" in after_input_name)
        or (after_peer_id is not None and "\x00" in after_peer_id)
    ):
        raise ValueError("invalid lineage cursor value")
    if direction not in ("upstream", "downstream"):
        raise ValueError("invalid lineage direction")
    if await artifact_run_scope(connection, namespace_id, artifact_id) is None:
        return None
    anchor = artifact_version.alias("anchor")
    anchor_run = run.alias("anchor_run")
    peer = artifact_version.alias("peer")
    peer_run = run.alias("peer_run")
    if direction == "upstream":
        anchor_col = artifact_lineage.c.artifact_version_id
        peer_col = artifact_lineage.c.consumed_artifact_version_id
    else:
        anchor_col = artifact_lineage.c.consumed_artifact_version_id
        peer_col = artifact_lineage.c.artifact_version_id
    edge_columns: list[
        ColumnElement[object] | ColumnElement[str] | ColumnElement[int]
    ] = [
        *scalar_projection(connection, artifact_lineage.c.artifact_version_id),
        *scalar_projection(connection, artifact_lineage.c.input_name),
        *scalar_projection(connection, artifact_lineage.c.consumed_artifact_version_id),
        *scalar_projection(connection, artifact_lineage.c.relation),
        *payload_projection(
            connection, artifact_lineage.c.created_at, TIMESTAMP_MAX_BYTES
        ),
        *_summary_projection(connection, peer, prefix="peer_"),
    ]
    statement = (
        select(*edge_columns)
        .select_from(
            artifact_lineage.join(anchor, anchor_col == anchor.c.id)
            .join(anchor_run, anchor.c.run_id == anchor_run.c.id)
            .join(peer, peer_col == peer.c.id)
            .join(peer_run, peer.c.run_id == peer_run.c.id)
            .outerjoin(node_instance, _producer(peer))
        )
        .where(
            anchor_col == artifact_id,
            anchor.c.status == PUBLISHED_STATUS,
            anchor_run.c.namespace_id == namespace_id,
            peer.c.status == PUBLISHED_STATUS,
            peer_run.c.namespace_id == namespace_id,
        )
        .order_by(artifact_lineage.c.input_name.asc(), peer_col.asc())
        .limit(take)
    )
    if after_input_name is not None and after_peer_id is not None:
        statement = statement.where(
            or_(
                artifact_lineage.c.input_name > after_input_name,
                and_(
                    artifact_lineage.c.input_name == after_input_name,
                    peer_col > after_peer_id,
                ),
            )
        )
    rows = (await connection.execute(statement)).mappings().all()
    edges: list[LineageEdgeRecord] = []
    for row in rows:
        _admit_columns(
            row,
            (
                "artifact_version_id",
                "input_name",
                "consumed_artifact_version_id",
                "relation",
                "created_at",
            ),
        )
        edges.append(
            LineageEdgeRecord(
                artifact_version_id=_required_text(row["artifact_version_id"]),
                input_name=_required_text(row["input_name"]),
                consumed_artifact_version_id=_required_text(
                    row["consumed_artifact_version_id"]
                ),
                relation=_required_text(row["relation"]),
                artifact=_summary_from_row(row, prefix="peer_"),
                created_at=_stored_timestamp(row["created_at"]),
            )
        )
    return tuple(edges)
