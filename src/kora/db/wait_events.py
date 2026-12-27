from datetime import datetime
from typing import Final

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import inbound_event
from kora.db.types import POSTGRESQL

WAIT_KIND_EXTERNAL_EVENT: Final = "event"
ROUTE: Final = "kora.wait.route:"
DELIVERY: Final = "kora.wait.delivery:"


async def reserve_key(
    connection: AsyncConnection,
    *,
    identity: str,
    namespace_id: str,
    name: str,
    key: str,
    digest: str,
    now: datetime,
) -> bool:
    insert = postgres_insert if connection.dialect.name == POSTGRESQL else sqlite_insert
    statement = (
        insert(inbound_event)
        .values(
            id=identity,
            namespace_id=namespace_id,
            name=name,
            idempotency_key=key,
            auth_kind="wait_route" if name.startswith(ROUTE) else "hmac",
            nonce=digest,
            payload={},
            received_at=now,
            consumed_by=[],
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["namespace_id", "name", "idempotency_key"]
        )
        .returning(inbound_event.c.id)
    )
    return await connection.scalar(statement) == identity


async def release_route(
    connection: AsyncConnection, namespace_id: str, wait_id: str
) -> None:
    await connection.execute(
        delete(inbound_event).where(
            inbound_event.c.id == wait_id,
            inbound_event.c.namespace_id == namespace_id,
            inbound_event.c.auth_kind == "wait_route",
            inbound_event.c.name.startswith(ROUTE),
        )
    )
