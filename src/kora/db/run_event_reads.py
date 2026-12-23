from collections.abc import Sequence
from typing import NamedTuple, cast

from sqlalchemy import (
    ColumnElement,
    Integer,
    Row,
    String,
    bindparam,
    column,
    literal_column,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.selectable import TextualSelect

from kora.db.cost_reads import bounded_text
from kora.db.run_event_page_v1 import (
    CORRUPT_EVENT_KEY,
    SQLITE_EVENT_FIELDS,
    SQLITE_EVENT_SCOPE,
)
from kora.db.tables import graph, graph_version, run
from kora.db.types import SQLITE

SQLITE_SOURCE = text("main.event INDEXED BY ix_event_run_page_bounded")
POSTGRES_SOURCE = text("event")
SCOPE = (
    column("namespace_id", String()) == bindparam("namespace_id", type_=String()),
    column("run_id", String()) == bindparam("run_id", type_=String()),
)
SQLITE_FIELDS = {
    name: literal_column(f"({field})", String())
    for name, field in SQLITE_EVENT_FIELDS.items()
}
POSTGRES_FIELDS = {name: column(name, String()) for name in SQLITE_EVENT_FIELDS}
EXPANDED_ACTOR = (
    text("""
    SELECT id, kind, at, node_instance_id, attempt_id,
           CASE WHEN pg_catalog.pg_column_size(actor) <=
               CASE
                   WHEN pg_catalog.pg_column_compression(actor) IS NULL THEN 2048
                   WHEN pg_catalog.pg_column_compression(actor) IN ('pglz', 'lz4')
                       THEN 576
               END
           THEN pg_catalog.jsonb_set_lax(
               actor, ARRAY[]::pg_catalog.text[], NULL::pg_catalog.jsonb,
               false, 'return_target'
           ) END AS actor
    FROM candidate
    """)
    .columns()
    .cte("expanded_actor")
    .prefix_with("MATERIALIZED")
)
SQLITE_SCOPE: ColumnElement[bool] = literal_column(SQLITE_EVENT_SCOPE)
CORRUPT_KEY = (
    select(literal_column("1", Integer()))
    .select_from(SQLITE_SOURCE)
    .where(*SCOPE, SQLITE_SCOPE, SQLITE_FIELDS["id"] == CORRUPT_EVENT_KEY)
    .exists()
    .select()
)
SQLITE_PAGE = text("""
    SELECT selected.id, CAST(selected.kind AS BLOB), CAST(selected.at AS BLOB),
           CAST(selected.actor AS BLOB) AS actor, selected.node_instance_id,
           selected.attempt_id,
           (SELECT CASE encoding WHEN 'UTF-8' THEN 1 WHEN 'UTF-16le' THEN 2
                       WHEN 'UTF-16be' THEN 3 ELSE 0 END FROM pragma_encoding()),
           ((selected.node_instance_id IS NULL OR node.run_id = :run_id)
            AND (selected.attempt_id IS NULL OR (
                parent.run_id = :run_id AND (selected.node_instance_id IS NULL
                OR owned.node_instance_id = selected.node_instance_id)
            ))),
           CASE WHEN octet_length(coalesce(node.node_path, parent.node_path)) <= 270
                THEN CAST(coalesce(node.node_path, parent.node_path) AS BLOB) END
    FROM (
        SELECT id, at, kind, actor, NULLIF(node_instance_id, '') AS node_instance_id,
               NULLIF(attempt_id, '') AS attempt_id FROM candidate
    ) AS selected
    LEFT JOIN main.node_instance AS node ON node.id = selected.node_instance_id
    LEFT JOIN main.attempt AS owned ON owned.id = selected.attempt_id
    LEFT JOIN main.node_instance AS parent ON parent.id = owned.node_instance_id
    ORDER BY selected.id DESC
    """).columns()
POSTGRES_PAGE = text("""
    SELECT selected.id, pg_catalog.convert_to(selected.kind, 'UTF8'), selected.at,
           CASE WHEN pg_catalog.octet_length(wire.actor) <= 1100
                THEN wire.actor END AS actor,
           selected.node_instance_id, selected.attempt_id, 1,
           ((selected.node_instance_id IS NULL OR node.run_id = :run_id)
            AND (selected.attempt_id IS NULL OR (
                parent.run_id = :run_id AND (selected.node_instance_id IS NULL
                OR owned.node_instance_id = selected.node_instance_id)
            ))),
           CASE WHEN pg_catalog.octet_length(
                         coalesce(node.node_path, parent.node_path)) <= 135
                THEN pg_catalog.convert_to(
                         coalesce(node.node_path, parent.node_path), 'UTF8') END
    FROM expanded_actor AS selected
    CROSS JOIN LATERAL (
        SELECT CASE WHEN pg_catalog.pg_column_size(selected.actor) <= 576 THEN
            CASE WHEN pg_catalog.jsonb_typeof(selected.actor) = 'object' THEN
                CASE WHEN selected.actor =
                        '{"kind":"system","component":"scheduler"}'::pg_catalog.jsonb
                     OR (
                        selected.actor->'kind' IN (
                            '"user"'::pg_catalog.jsonb, '"service"'::pg_catalog.jsonb)
                        AND pg_catalog.jsonb_typeof(selected.actor->'owner') = 'string'
                        AND pg_catalog.jsonb_typeof(selected.actor->'token_id')
                            = 'string'
                        AND selected.actor - ARRAY['kind', 'owner', 'token_id'] =
                            '{}'::pg_catalog.jsonb
                     )
                     THEN pg_catalog.convert_to(selected.actor::pg_catalog.text, 'UTF8')
                END
            END
        END AS actor OFFSET 0
    ) AS wire
    LEFT JOIN node_instance AS node ON node.id = selected.node_instance_id
    LEFT JOIN attempt AS owned ON owned.id = selected.attempt_id
    LEFT JOIN node_instance AS parent ON parent.id = owned.node_instance_id
    ORDER BY selected.id DESC
    """).columns()


class RunEventReadRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid retained run event")


NativeRunEvent = Row[
    object, object, object, object, object, object, object, object, object
]
NativeRunEvents = Sequence[NativeRunEvent]


def run_event_statement(
    sqlite: bool, ceiling: str | None, after: str | None
) -> TextualSelect:
    source = SQLITE_SOURCE if sqlite else POSTGRES_SOURCE
    fields = SQLITE_FIELDS if sqlite else POSTGRES_FIELDS
    key = fields["id"]
    projected = (field.label(name) for name, field in fields.items())
    scope = (*SCOPE, SQLITE_SCOPE) if sqlite else SCOPE
    query = select(*projected).select_from(source).where(*scope)
    if ceiling is not None:
        query = query.where(key <= bindparam("ceiling", type_=String()))
    if after is not None:
        query = query.where(key < bindparam("after", type_=String()))
    candidate = query.order_by(key.desc()).limit(bindparam("take", type_=Integer()))
    limited = candidate.cte("candidate").prefix_with("MATERIALIZED")
    if sqlite:
        return SQLITE_PAGE.add_cte(limited)
    return POSTGRES_PAGE.add_cte(limited, EXPANDED_ACTOR)


async def run_event_scope(
    connection: AsyncConnection, namespace_id: str, run_id: str
) -> bool:
    statement = (
        text(
            "SELECT 1 FROM main.run WHERE namespace_id = :ns AND id = :run "
            "AND (idempotency_key IS NULL OR idempotency_key NOT LIKE 'experiment %')"
        )
        if connection.dialect.name == SQLITE
        else text(
            "SELECT 1 FROM run WHERE namespace_id = :ns AND id = :run "
            "AND (idempotency_key IS NULL OR idempotency_key NOT LIKE 'experiment %')"
        )
    )
    return bool(await connection.scalar(statement, {"ns": namespace_id, "run": run_id}))


class RunGraph(NamedTuple):
    name: str
    version_id: str
    number: int
    graph_id: str


async def read_event_graph(
    connection: AsyncConnection, namespace_id: str, run_id: str
) -> RunGraph:
    statement = (
        select(
            bounded_text(connection, graph.c.name, 128),
            bounded_text(connection, graph_version.c.id, 52),
            graph_version.c.number,
            bounded_text(connection, graph.c.id, 52),
        )
        .select_from(run)
        .join(graph, graph.c.id == run.c.graph_id)
        .join(graph_version, graph_version.c.id == run.c.graph_version_id)
        .where(
            run.c.id == run_id,
            run.c.namespace_id == namespace_id,
            graph.c.namespace_id == namespace_id,
            graph_version.c.graph_id == graph.c.id,
        )
    )
    row = (await connection.execute(statement)).one_or_none()
    if (
        row is None
        or type(row[0]) is not str
        or type(row[1]) is not str
        or type(row[2]) is not int
        or type(row[3]) is not str
    ):
        raise RunEventReadRejected()
    return RunGraph(row[0], row[1], row[2], row[3])


SQLITE_DEBUG = text("""
    WITH bounded AS MATERIALIZED (
        SELECT id, CASE WHEN typeof(payload) = 'text' AND octet_length(payload) <= 16384
                        THEN CASE WHEN json_valid(payload) THEN payload END END AS doc
        FROM main.event WHERE namespace_id = :ns AND run_id = :run AND id IN :ids
    )
    SELECT id, doc -> 'reason', doc -> 'error_class', doc -> 'selected_targets',
           doc -> '$.deadline.reason', doc -> '$.failed_nodes.sample[0].error_class'
    FROM bounded
""")
POSTGRES_DEBUG = text("""
    WITH expanded AS MATERIALIZED (
        SELECT id, CASE WHEN pg_catalog.pg_column_size(payload) <= 8192 AND
                 (pg_catalog.pg_column_compression(payload) IS NULL OR
                  pg_catalog.pg_column_compression(payload) IN ('pglz', 'lz4'))
            THEN pg_catalog.jsonb_set_lax(payload, ARRAY[]::text[], NULL::jsonb,
                                          false, 'return_target') END AS value
        FROM event WHERE namespace_id = :ns AND run_id = :run AND id IN :ids
    ), bounded AS MATERIALIZED (
        SELECT id, CASE WHEN pg_catalog.pg_column_size(value) <= 8192
                        THEN value END AS doc
        FROM expanded
    )
    SELECT id,
           CASE WHEN pg_catalog.jsonb_typeof(reason) = 'string' THEN reason::text END,
           CASE WHEN pg_catalog.jsonb_typeof(error) = 'string' THEN error::text END,
           CASE WHEN pg_catalog.jsonb_typeof(targets) = 'array' THEN
               CASE WHEN pg_catalog.jsonb_array_length(targets) <= 64 AND NOT EXISTS (
                   SELECT 1 FROM pg_catalog.jsonb_array_elements(targets) AS t(value)
                   WHERE pg_catalog.jsonb_typeof(t.value) <> 'string'
               ) THEN targets::text END
           END,
           CASE WHEN pg_catalog.jsonb_typeof(deadline) = 'string'
                THEN deadline::text END,
           CASE WHEN pg_catalog.jsonb_typeof(failure) = 'string' THEN failure::text END
    FROM (
        SELECT id, doc -> 'reason' AS reason, doc -> 'error_class' AS error,
               doc -> 'selected_targets' AS targets,
               doc #> '{deadline,reason}' AS deadline,
               doc #> '{failed_nodes,sample,0,error_class}' AS failure
        FROM bounded
    ) AS fields
""")


class EventDetails(NamedTuple):
    reason: object
    error_class: object
    targets: object
    deadline: object
    failure: object


async def read_event_details(
    connection: AsyncConnection, namespace_id: str, run_id: str, ids: tuple[str, ...]
) -> dict[str, EventDetails]:
    if not ids:
        return {}
    if len(ids) > 100:
        raise RunEventReadRejected()
    query = SQLITE_DEBUG if connection.dialect.name == SQLITE else POSTGRES_DEBUG
    result = await connection.execute(
        query.bindparams(bindparam("ids", expanding=True, type_=String())),
        {"ns": namespace_id, "run": run_id, "ids": ids},
    )
    return {row[0]: EventDetails(*row[1:]) for row in result}


async def read_terminal_event(
    connection: AsyncConnection, namespace_id: str, run_id: str, status: str
) -> EventDetails | None:
    sqlite = connection.dialect.name == SQLITE
    fields = SQLITE_FIELDS if sqlite else POSTGRES_FIELDS
    scope = (*SCOPE, SQLITE_SCOPE) if sqlite else SCOPE
    statement = (
        select(fields["id"])
        .select_from(SQLITE_SOURCE if sqlite else POSTGRES_SOURCE)
        .where(*scope, fields["kind"] == "run." + status)
        .order_by(fields["id"].desc())
        .limit(1)
    )
    identity = await connection.scalar(
        statement, {"namespace_id": namespace_id, "run_id": run_id}
    )
    if not isinstance(identity, str) or identity == CORRUPT_EVENT_KEY:
        return None
    details = await read_event_details(connection, namespace_id, run_id, (identity,))
    return details.get(identity)


async def read_result_status(
    connection: AsyncConnection, namespace_id: str, run_id: str
) -> str | None:
    statement = (
        text("""
            SELECT CASE WHEN status IN
                        ('pending', 'running', 'failed', 'cancelled', 'succeeded')
                        THEN status END
            FROM main.run WHERE namespace_id = :ns AND id = :run
        """)
        if connection.dialect.name == SQLITE
        else text("""
            SELECT CASE WHEN status IN
                        ('pending', 'running', 'failed', 'cancelled', 'succeeded')
                        THEN status END
            FROM run WHERE namespace_id = :ns AND id = :run
        """)
    )
    value: object = await connection.scalar(
        statement, {"ns": namespace_id, "run": run_id}
    )
    return value if isinstance(value, str) else None


async def read_run_event_page(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    ceiling: str | None,
    after: str | None,
    limit: int,
) -> NativeRunEvents:
    if not 1 <= limit <= 100:
        raise ValueError("invalid run event page limit")
    parameters: dict[str, str | int | None] = {
        "namespace_id": namespace_id,
        "run_id": run_id,
        "ceiling": ceiling,
        "after": after,
        "take": limit + 1,
    }
    sqlite = connection.dialect.name == SQLITE
    if sqlite and await connection.scalar(CORRUPT_KEY, parameters):
        raise RunEventReadRejected()
    result = await connection.execute(
        run_event_statement(sqlite, ceiling, after), parameters
    )
    return cast("NativeRunEvents", result.all())
