from dataclasses import dataclass

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import node_instance

STATES = (
    "pending",
    "ready",
    "queued",
    "running",
    "waiting",
    "succeeded",
    "failed",
    "upstream_failed",
    "cancelled",
    "skipped",
)


@dataclass(frozen=True, slots=True)
class DependencyNodeState:
    status: str
    unbound: bool
    unexpired: bool


async def read_dependency_node(
    connection: AsyncConnection,
    run_id: str,
    path: str,
    kind: str,
    trigger_rule: str,
    *,
    node_id: str | None = None,
) -> DependencyNodeState | None:
    fields = node_instance.c
    statement = select(
        case((fields.status.in_(STATES), fields.status)),
        fields.current_attempt_id.is_(None),
        fields.deadline_expired_at.is_(None),
    ).where(
        fields.run_id == run_id,
        fields.node_path == path,
        fields.kind == kind,
        fields.trigger_rule == trigger_rule,
        fields.top_level.is_(True),
        fields.subgraph_attempt == 1,
    )
    if node_id is not None:
        statement = statement.where(fields.id == node_id)
    with await connection.execute(statement) as result:
        row = result.one_or_none()
    if row is None or type(row[0]) is not str:
        return None
    return DependencyNodeState(row[0], row[1], row[2])


async def selected_target(
    connection: AsyncConnection,
    run_id: str,
    owner: str,
    targets: tuple[str, ...],
    *,
    consumed: dict[str, str] | None = None,
) -> str | None:
    node = node_instance.c
    selection = case(
        *((node.branch_selection == [target], target) for target in targets)
    )
    statement = select(selection).where(
        node.run_id == run_id,
        node.node_path == owner,
        node.top_level.is_(True),
        node.subgraph_attempt == 1,
        node.kind == "branch",
        node.status == "succeeded",
        node.current_attempt_id.is_(None),
        node.attempt_count == 0,
        node.deadline_expired_at.is_(None),
    )
    if consumed is not None:
        statement = statement.where(node.consumed_versions == consumed)
    result = await connection.scalar(statement)
    return result if isinstance(result, str) else None
