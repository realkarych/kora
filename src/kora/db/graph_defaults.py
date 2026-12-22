from datetime import datetime

from sqlalchemy import String, delete, func, insert, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from kora.db.protection import (
    GraphProtected,
    Protection,
    guard_default,
    insert_protection,
    protection,
)
from kora.db.tables import graph, graph_default, graph_version


def default_number(graph_id: ColumnElement[str]) -> ColumnElement[int]:
    selected = (
        select(graph_default.c.number)
        .where(graph_default.c.graph_id == graph_id)
        .correlate(graph)
        .scalar_subquery()
    )
    latest = (
        select(graph_version.c.number)
        .where(
            graph_version.c.graph_id == graph_id,
            graph_version.c.status != literal_column("'trial'", String()),
        )
        .order_by(graph_version.c.number.desc())
        .limit(1)
        .correlate(graph)
        .scalar_subquery()
    )
    return func.coalesce(selected, latest)


async def clear_graph_default(writer: AsyncConnection, graph_id: str) -> None:
    await guard_default(writer, graph_id)
    await writer.execute(
        delete(graph_default).where(graph_default.c.graph_id == graph_id)
    )


async def save_graph_default(
    writer: AsyncConnection, graph_id: str, number: int, at: datetime
) -> None:
    await guard_default(writer, graph_id)
    await _select(writer, graph_id, number, at)


async def select_protected_version(
    writer: AsyncConnection, expected: Protection, selected: Protection, at: datetime
) -> None:
    graph_id = expected.graph_id
    if (
        not expected.enabled
        or not selected.enabled
        or graph_id != selected.graph_id
        or selected.revision != expected.revision + 1
        or await protection(writer) != expected
        or selected.settings_digest != expected.settings_digest
    ):
        raise GraphProtected()
    number = await writer.scalar(
        select(graph_version.c.number)
        .where(
            graph_version.c.graph_id == graph_id,
            graph_version.c.status == "active",
            graph_version.c.id == selected.baseline_id,
            graph_version.c.deployment_digest == selected.baseline_digest,
        )
        .with_for_update(read=True)
    )
    if type(number) is not int:
        raise GraphProtected()
    await _select(writer, graph_id, number, at)
    await insert_protection(writer, selected, at)


async def _select(
    writer: AsyncConnection, graph_id: str, number: int, at: datetime
) -> None:
    with await writer.execute(
        update(graph_default)
        .where(graph_default.c.graph_id == graph_id)
        .values(number=number, updated_at=at)
    ) as changed:
        if changed.rowcount == 0:
            await writer.execute(
                insert(graph_default).values(
                    graph_id=graph_id, number=number, created_at=at, updated_at=at
                )
            )
