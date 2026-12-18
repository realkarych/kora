from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import is_identifier
from kora.db.tables import graph, trigger_binding
from kora.db.transactions import writer_transaction
from kora.db.types import normalise_timestamp


def occurrence_key(version_id: str, fire_at: datetime) -> str:
    if not is_identifier(version_id):
        raise ValueError("Invalid cron graph version.")
    return f"cron:{version_id}:{normalise_timestamp(fire_at).isoformat(' ')}"


@dataclass(frozen=True)
class DueCron:
    namespace_id: str
    graph_id: str
    binding_id: str
    revision: int
    fire_at: datetime

    def key(self, version_id: str) -> str:
        return occurrence_key(version_id, self.fire_at)

    async def advance(
        self,
        connection: AsyncConnection,
        *,
        version_id: str,
        event_id: str,
        next_fire: datetime,
        now: datetime,
    ) -> bool:
        writer_transaction(connection)
        if not self.fire_at <= now < next_fire:
            raise ValueError("A cron occurrence must advance to a future instant.")
        fields = trigger_binding.c
        statement = (
            update(trigger_binding)
            .where(
                fields.id == self.binding_id,
                fields.graph_id == self.graph_id,
                fields.kind == "cron",
                fields.binding_revision == self.revision,
                fields.next_fire_at == self.fire_at,
                select(graph.c.id)
                .where(
                    graph.c.id == self.graph_id,
                    graph.c.namespace_id == self.namespace_id,
                )
                .exists(),
            )
            .values(
                last_fired_key=self.key(version_id),
                observation={"version": 1, "event_id": event_id},
                next_fire_at=next_fire,
                updated_at=now,
            )
            .returning(fields.id)
        )
        return await connection.scalar(statement) == self.binding_id


class DueCronSweep:
    def __init__(self, namespace_id: str | None = None) -> None:
        self.namespace_id = namespace_id
        self.cursor: tuple[datetime, str] | None = None

    async def next_due(self, reader: AsyncConnection, now: datetime) -> DueCron | None:
        fields = trigger_binding.c
        statement = (
            select(
                graph.c.namespace_id,
                fields.graph_id,
                fields.id,
                fields.binding_revision,
                fields.next_fire_at,
            )
            .join(graph, fields.graph_id == graph.c.id)
            .where(
                fields.kind == "cron",
                fields.next_fire_at <= normalise_timestamp(now),
            )
            .order_by(fields.next_fire_at, fields.id)
            .limit(1)
        )
        if self.namespace_id is not None:
            statement = statement.where(graph.c.namespace_id == self.namespace_id)
        if self.cursor is not None:
            statement = statement.where(
                tuple_(fields.next_fire_at, fields.id) > self.cursor
            )
        with await reader.execute(statement) as result:
            row = result.one_or_none()
        if row is None:
            self.cursor = None
            return None
        due = DueCron(*row)
        self.cursor = (due.fire_at, due.binding_id)
        return due
