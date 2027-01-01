from datetime import datetime

from sqlalchemy import (
    Executable,
    Text,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    literal_column,
    select,
    text,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.admission_reason_query import BOUNDED, EXPANDED
from kora.db.admission_reason_v1 import MAX_REASON_BYTES
from kora.db.admission_wait_v1 import DUE_ROWS, OPEN_ROWS
from kora.db.graph_physical_work import PhysicalWorkRejected
from kora.db.known_run_queries import EXPLAINED_WAITS, RunColumns, run_time
from kora.db.tables import wait
from kora.db.types import SQLITE, JsonObject, UtcTimestamp


def open_wait_statement(dialect: str, node_id: str) -> Executable:
    identity = column("id", Text())
    return (
        select(identity, column("kind", Text()), column("attempt_id", Text()))
        .select_from(
            text("main.wait INDEXED BY ix_wait_open_owner")
            if dialect == SQLITE
            else text("ONLY wait")
        )
        .where(column("node_instance_id", Text()) == node_id, literal_column(OPEN_ROWS))
        .order_by(identity)
        .limit(2)
    )


async def open_wait_matches(
    connection: AsyncConnection, node_id: str, expected_wait_id: str | None
) -> bool:
    with await connection.execute(
        open_wait_statement(connection.dialect.name, node_id)
    ) as result:
        rows = result.all()
    return rows == (
        [] if expected_wait_id is None else [(expected_wait_id, "admission", None)]
    )


async def due_admission_wait(
    connection: AsyncConnection, node_id: str, now: datetime
) -> str | None:
    with await connection.execute(
        open_wait_statement(connection.dialect.name, node_id)
    ) as result:
        rows = result.all()
    if len(rows) != 1:
        return None
    identity, kind, attempt_id = rows[0]
    if kind != "admission" or attempt_id is not None:
        return None
    with await connection.execute(
        select(wait.c.wake_at).where(wait.c.id == identity)
    ) as result:
        wake = result.scalar_one_or_none()
    return str(identity) if wake is not None and wake <= now else None


def due_admission_statement(
    dialect: str,
    now: datetime,
    after: tuple[datetime, str, str] | None = None,
) -> Executable:
    wake = column("wake_at", UtcTimestamp())
    node = column("node_instance_id", Text())
    identity = column("id", Text())
    statement = (
        select(wake, node, identity)
        .select_from(
            text("main.wait INDEXED BY ix_wait_admission_due")
            if dialect == SQLITE
            else text("ONLY wait")
        )
        .where(literal_column(DUE_ROWS), wake <= now)
        .order_by(wake, node, identity)
        .limit(100)
    )
    return (
        statement
        if after is None
        else statement.where(tuple_(wake, node, identity) > after)
    )


async def admission_wait_time(
    connection: AsyncConnection, wait_id: str, *, include_signals: bool
) -> datetime | None:
    sqlite = connection.dialect.name == SQLITE
    fields = RunColumns(sqlite)
    query = (
        select(fields.timestamp("updated_at"))
        .select_from(wait)
        .where(wait.c.id == wait_id)
    )
    if not include_signals:
        query = query.where(wait.c.subscription.is_(None), wait.c.observation.is_(None))
    stamp: object = await connection.scalar(query)
    if stamp is None:
        return None
    encoding = "UTF-8"
    if sqlite:
        current: object = await connection.scalar(text("PRAGMA encoding"))
        if current not in ("UTF-8", "UTF-16le", "UTF-16be"):
            return None
        encoding = str(current)
    try:
        return run_time(stamp, encoding)
    except PhysicalWorkRejected:
        return None


async def same_admission_reason(
    connection: AsyncConnection, wait_id: str, expected: JsonObject
) -> bool:
    reason = wait.c.reason
    if connection.dialect.name == SQLITE:
        fits = and_(
            func.typeof(reason) == "text",
            func.octet_length(reason) <= 2 * MAX_REASON_BYTES,
        )
        query = select(case((fits, reason == expected), else_=False)).where(
            wait.c.id == wait_id
        )
        return await connection.scalar(query) is True
    candidate = (
        select(wait.c.node_instance_id.label("owner"), *EXPLAINED_WAITS.postgres_fields)
        .select_from(wait)
        .where(wait.c.id == wait_id)
        .cte("reason_candidates")
        .prefix_with("MATERIALIZED")
    )
    stored = cast(column("r"), Text()).collate("C")
    matches = stored == cast(literal(expected, type_=reason.type), Text())
    comparison = (
        select(matches)
        .select_from(text("bounded_reasons"))
        .add_cte(candidate, EXPANDED, BOUNDED)
    )
    return await connection.scalar(comparison) is True
