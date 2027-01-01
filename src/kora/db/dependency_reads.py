import re
from dataclasses import dataclass

from sqlalchemy import (
    ColumnElement,
    FromClause,
    and_,
    bindparam,
    case,
    false,
    select,
    true,
)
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

    def path(self, name: str) -> str:
        if not self.valid() or not LOCAL_NAME.fullmatch(name):
            raise ValueError("invalid body occurrence")
        return f"{self.wrapper}@{self.number}.{name}"

    def owns(self, path: str) -> bool:
        local = path.rpartition(".")[2]
        return (
            self.valid()
            and LOCAL_NAME.fullmatch(local) is not None
            and self.path(local) == path
        )

    def valid(self) -> bool:
        return (
            type(self.number) is int
            and 1 <= self.number <= 100
            and is_identifier(self.wrapper_id)
            and LOCAL_NAME.fullmatch(self.wrapper) is not None
        )


def current_body(run_id: str, body: BodyIteration | None) -> ColumnElement[bool]:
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
    table: FromClause,
    run_id: str,
    name: str,
    body: BodyIteration | None,
    invariant: bool = False,
) -> ColumnElement[bool]:
    if not LOCAL_NAME.fullmatch(name):
        return false()
    node = table.c
    number = 1 if body is None or invariant else body.number
    path = name if body is None else f"{body.wrapper}@{number}.{name}"
    return and_(
        node.run_id == run_id,
        node.node_path == path,
        node.top_level.is_(body is None),
        node.subgraph_attempt == number,
    )


@dataclass(frozen=True, slots=True)
class DependencyNodeState:
    status: str
    unbound: bool
    unexpired: bool


_DEPENDENCY_STATE = select(
    case((node_instance.c.status.in_(STATES), node_instance.c.status)),
    node_instance.c.current_attempt_id.is_(None),
    node_instance.c.deadline_expired_at.is_(None),
)
_TOP_LEVEL_DEPENDENCY = _DEPENDENCY_STATE.where(
    node_instance.c.run_id == bindparam("run_id", type_=node_instance.c.run_id.type),
    node_instance.c.node_path
    == bindparam("node_path", type_=node_instance.c.node_path.type),
    node_instance.c.top_level.is_(True),
    node_instance.c.subgraph_attempt == 1,
    node_instance.c.kind == bindparam("kind", type_=node_instance.c.kind.type),
    node_instance.c.trigger_rule
    == bindparam("trigger_rule", type_=node_instance.c.trigger_rule.type),
)


async def read_dependency_node(
    connection: AsyncConnection,
    run_id: str,
    path: str,
    kind: str,
    trigger_rule: str,
    *,
    node_id: str | None = None,
    body: BodyIteration | None = None,
    invariant: bool = False,
) -> DependencyNodeState | None:
    if body is not None and not body.valid():
        return None
    params: dict[str, str] | None = None
    if (
        body is None
        and node_id is None
        and kind != "subgraph"
        and LOCAL_NAME.fullmatch(path) is not None
    ):
        params = {
            "run_id": run_id,
            "node_path": path,
            "kind": kind,
            "trigger_rule": trigger_rule,
        }
        statement = _TOP_LEVEL_DEPENDENCY
    else:
        fields = node_instance.c
        statement = _DEPENDENCY_STATE.where(
            current_body(run_id, body),
            (
                _instance(node_instance, run_id, path, body, invariant)
                if body is not None
                or kind != "subgraph"
                or not LOCAL_NAME.fullmatch(path)
                else and_(
                    fields.run_id == run_id,
                    fields.top_level.is_(True),
                    fields.node_path == path,
                    fields.subgraph_attempt.between(1, 100),
                )
            ),
            fields.kind == kind,
            fields.trigger_rule == trigger_rule,
        )
        if node_id is not None:
            statement = statement.where(fields.id == node_id)
    with await connection.execute(statement, params) as result:
        row = result.one_or_none()
    if row is None or type(row[0]) is not str:
        return None
    return DependencyNodeState(row[0], row[1], row[2])


def rejected_route(
    run_id: str, body: BodyIteration, targets: tuple[str, ...]
) -> ColumnElement[bool]:
    if not body.valid() or not targets:
        return false()
    target = node_instance.alias("rejected_target")
    empty = and_(
        target.c.status.in_(("skipped", "cancelled")),
        target.c.attempt_count == 0,
        target.c.current_attempt_id.is_(None),
        ~select(attempt.c.id).where(attempt.c.node_instance_id == target.c.id).exists(),
        ~select(artifact_version.c.id)
        .where(artifact_version.c.node_instance_id == target.c.id)
        .exists(),
    )
    return and_(
        node_instance.c.branch_selection == [],
        *(
            select(target.c.id)
            .where(_instance(target, run_id, name, body), empty)
            .exists()
            for name in targets
        ),
    )


async def selected_target(
    connection: AsyncConnection,
    run_id: str,
    owner: str,
    targets: tuple[str, ...],
    *,
    consumed: dict[str, str] | None = None,
    source: tuple[str, str] | None = None,
    body: BodyIteration | None = None,
    invariant: bool = False,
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
            node_instance.join(
                parent, _instance(parent, run_id, producer, body, invariant)
            )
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
            current_body(run_id, body),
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


async def selected_group(
    connection: AsyncConnection,
    run_id: str,
    owner: str,
    choices: tuple[tuple[str, ...], ...],
    *,
    consumed: dict[str, str] | None = None,
) -> tuple[str, ...] | None:
    node = node_instance.c
    if not choices or not all(choices):
        return None
    selection = case(
        *(
            (node.branch_selection == list(group), index)
            for index, group in enumerate(choices)
        )
    )
    statement = select(selection).where(
        current_body(run_id, None),
        _instance(node_instance, run_id, owner, None),
        node.kind == "branch",
        node.status == "succeeded",
        node.current_attempt_id.is_(None),
        node.attempt_count == 0,
        node.deadline_expired_at.is_(None),
    )
    if consumed is not None:
        statement = statement.where(node.consumed_versions == consumed)
    rows = (await connection.scalars(statement.limit(2))).all()
    if len(rows) != 1 or type(rows[0]) is not int:
        return None
    return choices[rows[0]]
