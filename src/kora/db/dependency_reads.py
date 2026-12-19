import re
from dataclasses import dataclass

from sqlalchemy import ColumnElement, FromClause, and_, case, false, select, true
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import is_identifier
from kora.db.tables import artifact_version, attempt, node_instance

LOCAL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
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
class BodyIteration:
    wrapper_id: str
    wrapper: str
    number: int

    def valid(self) -> bool:
        return (
            type(self.number) is int
            and 1 <= self.number <= 100
            and is_identifier(self.wrapper_id)
            and LOCAL_NAME.fullmatch(self.wrapper) is not None
        )


def _current_body(run_id: str, body: BodyIteration | None) -> ColumnElement[bool]:
    if body is None:
        return true()
    wrapper = node_instance.alias("wrapper").c
    return (
        select(wrapper.id)
        .where(
            wrapper.run_id == run_id,
            wrapper.id == body.wrapper_id,
            wrapper.node_path == body.wrapper,
            wrapper.top_level.is_(True),
            wrapper.kind == "subgraph",
            wrapper.subgraph_attempt == body.number,
            wrapper.status == "running",
            wrapper.deadline_expired_at.is_(None),
        )
        .exists()
    )


def _instance(
    table: FromClause, run_id: str, name: str, body: BodyIteration | None
) -> ColumnElement[bool]:
    if not LOCAL_NAME.fullmatch(name):
        return false()
    node = table.c
    path = name if body is None else f"{body.wrapper}@{body.number}.{name}"
    return and_(
        node.run_id == run_id,
        node.node_path == path,
        node.top_level.is_(body is None),
        node.subgraph_attempt == (1 if body is None else body.number),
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
    body: BodyIteration | None = None,
) -> DependencyNodeState | None:
    if body is not None and not body.valid():
        return None
    fields = node_instance.c
    statement = select(
        case((fields.status.in_(STATES), fields.status)),
        fields.current_attempt_id.is_(None),
        fields.deadline_expired_at.is_(None),
    ).where(
        _current_body(run_id, body),
        _instance(node_instance, run_id, path, body),
        fields.kind == kind,
        fields.trigger_rule == trigger_rule,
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
    source: tuple[str, str] | None = None,
    body: BodyIteration | None = None,
) -> str | None:
    if (
        not targets
        or owner in targets
        or len(set(targets)) != len(targets)
        or any(not LOCAL_NAME.fullmatch(name) for name in targets)
        or (body is not None and (not body.valid() or source is None))
    ):
        return None
    node = node_instance.c
    direct = node_instance.alias("direct")
    selection = case(
        *(
            (
                and_(
                    node.branch_selection == [target],
                    select(direct.c.id)
                    .where(_instance(direct, run_id, target, body))
                    .exists(),
                ),
                target,
            )
            for target in targets
        )
    )
    instances: FromClause = node_instance
    current: ColumnElement[bool] = true()
    if source is not None:
        if consumed is None or len(consumed) != 1:
            return None
        (version,) = consumed.values()
        producer, output = source
        if not is_identifier(version) or not LOCAL_NAME.fullmatch(output):
            return None
        parent = node_instance.alias("producer")
        artifact = artifact_version.c
        active = attempt.c
        instances = (
            node_instance.join(parent, _instance(parent, run_id, producer, body))
            .join(attempt, active.id == parent.c.current_attempt_id)
            .join(
                artifact_version,
                and_(
                    artifact.node_instance_id == parent.c.id,
                    artifact.output_name == output,
                    artifact.status == "published",
                ),
            )
        )
        current = and_(
            parent.c.status == "succeeded",
            active.node_instance_id == parent.c.id,
            active.status == "succeeded",
            artifact.run_id == run_id,
            artifact.attempt_id == active.id,
            artifact.worker_id == active.worker_id,
            artifact.id == version,
        )
    statement = (
        select(selection, current)
        .select_from(instances)
        .where(
            _current_body(run_id, body),
            _instance(node_instance, run_id, owner, body),
            node.kind == "branch",
            node.status == "succeeded",
            node.current_attempt_id.is_(None),
            node.attempt_count == 0,
            node.deadline_expired_at.is_(None),
        )
        .limit(2)
    )
    if consumed is not None:
        statement = statement.where(node.consumed_versions == consumed)
    with await connection.execute(statement) as result:
        rows = result.all()
    if len(rows) != 1 or rows[0][1] is not True:
        return None
    return rows[0][0] if isinstance(rows[0][0], str) else None
