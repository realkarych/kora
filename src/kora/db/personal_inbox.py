from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import personal_inbox_item as table


async def acknowledge(
    connection: AsyncConnection, namespace: str, identity: str, now: datetime
) -> dict[str, object] | None:
    c = table.c
    statement = select(table).where(c.namespace_id == namespace)
    await connection.execute(
        update(table)
        .where(
            c.namespace_id == namespace,
            c.id == identity,
            c.status == "unread",
        )
        .values(status="read", acknowledged_at=now, updated_at=now)
    )
    row = (
        (await connection.execute(statement.where(c.id == identity)))
        .mappings()
        .one_or_none()
    )

    return None if row is None else {str(key): value for key, value in row.items()}


async def inbox_entries(
    connection: AsyncConnection,
    namespace: str,
    status: str,
    before: str | None,
    limit: int,
) -> list[dict[str, object]]:
    c = table.c
    statement = select(table).where(c.namespace_id == namespace)
    if before is not None:
        statement = statement.where(c.id < before)
    if status != "all":
        statement = statement.where(c.status == status)
    rows = (
        (await connection.execute(statement.order_by(c.id.desc()).limit(limit)))
        .mappings()
        .all()
    )

    return [{str(key): value for key, value in row.items()} for row in rows]
