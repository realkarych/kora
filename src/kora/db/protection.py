from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import bindparam, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import graph, graph_protection, graph_version
from kora.db.team_authorization_schema import protection_available


class GraphProtected(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Protection:
    revision: int
    namespace_id: str
    graph_id: str
    baseline_id: str
    baseline_digest: str
    shape_digest: str
    prompt_digest: str
    suite_digest: str
    rules_digest: str
    settings_digest: str
    enabled: bool


_FIELDS = graph_protection.c
_RECORDS = select(
    _FIELDS.revision,
    _FIELDS.namespace_id,
    _FIELDS.graph_id,
    _FIELDS.baseline_id,
    _FIELDS.baseline_digest,
    _FIELDS.shape_digest,
    _FIELDS.prompt_digest,
    _FIELDS.suite_digest,
    _FIELDS.rules_digest,
    _FIELDS.settings_digest,
    _FIELDS.enabled,
)
LATEST_PROTECTION = _RECORDS.order_by(_FIELDS.revision.desc()).limit(1)
GRAPH_PROTECTION = (
    _RECORDS.where(_FIELDS.graph_id <= bindparam("graph_id"))
    .order_by(_FIELDS.graph_id.desc(), _FIELDS.revision.desc())
    .limit(1)
)


async def protection(
    connection: AsyncConnection, graph_id: str | None = None
) -> Protection | None:
    if graph_id is None:
        row = (await connection.execute(LATEST_PROTECTION)).one_or_none()
    else:
        result = await connection.execute(GRAPH_PROTECTION, {"graph_id": graph_id})
        row = result.one_or_none()
        if row is not None and row.graph_id != graph_id:
            return None
    return None if row is None else Protection(*row)


async def guard_default(
    writer: AsyncConnection, graph_id: str, *, reuse: str | None = None
) -> None:
    await writer.scalar(
        select(graph.c.id).where(graph.c.id == graph_id).with_for_update(read=True)
    )
    if not await writer.run_sync(protection_available):
        raise GraphProtected()
    latest = await protection(writer, graph_id)
    if latest is not None and latest.enabled and latest.baseline_id != reuse:
        raise GraphProtected()


async def lock_protection_graph(
    writer: AsyncConnection, namespace_id: str, graph_id: str
) -> str | None:
    return await writer.scalar(
        select(graph.c.name)
        .where(graph.c.id == graph_id, graph.c.namespace_id == namespace_id)
        .with_for_update()
    )


async def deployment_digest(connection: AsyncConnection, version_id: str) -> str | None:
    return await connection.scalar(
        select(graph_version.c.deployment_digest).where(
            graph_version.c.id == version_id
        )
    )


async def insert_protection(
    writer: AsyncConnection, record: Protection, created_at: datetime
) -> None:
    await writer.execute(
        insert(graph_protection).values(**asdict(record), created_at=created_at)
    )
