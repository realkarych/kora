from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text
from kora.db.run_event_page_v1 import ACTOR_BYTES
from kora.db.tables import event, graph, graph_version, run, run_account


class InvalidRunVersion(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RunListRecord:
    run_id: str
    graph: str
    version_id: str
    status: str
    target_key: str | None
    actor: str | None
    account_id: str | None
    revision: int | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


async def read_run_page(
    connection: AsyncConnection,
    namespace_id: str,
    *,
    graph_name: str | None,
    target: str | None,
    status: str | None,
    since: datetime | None,
    until: datetime | None,
    after: tuple[datetime, str] | None,
    limit: int,
) -> tuple[RunListRecord, ...]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid run page size.")
    runs = run.c
    selection = (
        select(runs.id, runs.created_at, graph.c.name)
        .select_from(run)
        .join(graph, graph.c.id == runs.graph_id)
        .where(
            runs.namespace_id == namespace_id,
            or_(
                runs.idempotency_key.is_(None),
                ~runs.idempotency_key.startswith("experiment "),
            ),
            graph.c.namespace_id == namespace_id,
        )
        .order_by(runs.created_at.desc(), runs.id.desc())
        .limit(limit + 1)
    )
    if graph_name is not None:
        selection = selection.where(graph.c.name == graph_name)
    if target is not None:
        selection = selection.where(runs.target_key == target)
    if status is not None:
        selection = selection.where(runs.status == status)
    if since is not None:
        selection = selection.where(runs.created_at >= since)
    if until is not None:
        selection = selection.where(runs.created_at < until)
    if after is not None:
        at, identity = after
        selection = selection.where(
            or_(runs.created_at < at, and_(runs.created_at == at, runs.id < identity))
        )
    page = selection.subquery()
    actor = (
        select(bounded_text(connection, event.c.actor, ACTOR_BYTES))
        .where(
            event.c.namespace_id == namespace_id,
            event.c.run_id == page.c.id,
            event.c.kind == "run.created",
            event.c.node_instance_id.is_(None),
            event.c.attempt_id.is_(None),
        )
        .order_by(event.c.id)
        .limit(1)
        .correlate(page)
        .scalar_subquery()
    )
    statement = (
        select(
            graph_version.c.graph_id == runs.graph_id,
            bounded_text(connection, runs.id, 26),
            bounded_text(connection, page.c.name, 64),
            bounded_text(connection, runs.graph_version_id, 26),
            bounded_text(connection, runs.status, 16),
            bounded_text(connection, runs.target_key, 256),
            actor,
            bounded_text(connection, run_account.c.graph_id, 26),
            run_account.c.revision,
            runs.created_at,
            runs.started_at,
            runs.finished_at,
        )
        .select_from(page)
        .join(run, runs.id == page.c.id)
        .outerjoin(graph_version, graph_version.c.id == runs.graph_version_id)
        .outerjoin(
            run_account,
            and_(
                run_account.c.run_id == runs.id, run_account.c.graph_id == runs.graph_id
            ),
        )
        .order_by(page.c.created_at.desc(), page.c.id.desc())
    )
    records: list[RunListRecord] = []
    with await connection.execute(statement) as result:
        for row in result:
            if row[0] is not True:
                raise InvalidRunVersion()
            records.append(RunListRecord(*row[1:]))
    return tuple(records)
