from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text
from kora.db.tables import approval_request, node_instance, run, wait


@dataclass(frozen=True, slots=True)
class ActionRecord:
    approval_id: str
    node_id: str
    step: str
    bound_commit_sha: str
    observed_head_sha: str | None
    approved_at: datetime


async def read_actions(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    after: str | None,
    limit: int,
) -> tuple[ActionRecord, ...]:
    request, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
    statement = (
        select(
            bounded_text(connection, request.id, 26),
            bounded_text(connection, node.id, 26),
            bounded_text(connection, node.node_path, 2048),
            bounded_text(connection, request.bound_commit_sha, 64),
            bounded_text(connection, request.observed_head_sha, 64),
            request.updated_at,
        )
        .select_from(
            approval_request.join(wait, request.wait_id == timer.id)
            .join(node_instance, request.node_instance_id == node.id)
            .join(run, node.run_id == parent.id)
        )
        .where(
            parent.namespace_id == namespace_id,
            parent.id == run_id,
            timer.node_instance_id == node.id,
            timer.kind == "approval",
            timer.status == "resolved",
            request.status == "approved",
            request.bound_commit_sha.is_not(None),
        )
        .order_by(request.id)
        .limit(limit + 1)
    )
    if after is not None:
        statement = statement.where(request.id > after)
    rows = await connection.execute(statement)
    return tuple(ActionRecord(*row) for row in rows)
