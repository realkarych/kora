from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Text, case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text, payload_projection
from kora.db.tables import (
    approval_request,
    node_instance,
    personal_publication_action,
    run,
    wait,
)


@dataclass(frozen=True, slots=True)
class ActionRecord:
    approval_id: str
    node_id: str
    step: str
    bound_commit_sha: str
    observed_head_sha: str | None
    approved_at: datetime
    draft_action: str | None


async def read_actions(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    after: str | None,
    limit: int,
) -> tuple[ActionRecord, ...]:
    request, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
    observation, _ = payload_projection(connection, timer.observation, 65_536)
    draft = timer.observation.op("->")(literal("draft_action"))
    binding = timer.observation.op("->>", return_type=Text())(
        literal("bound_commit_sha")
    )
    statement = (
        select(
            bounded_text(connection, request.id, 26),
            bounded_text(connection, node.id, 26),
            bounded_text(connection, node.node_path, 2048),
            bounded_text(connection, request.bound_commit_sha, 64),
            bounded_text(connection, request.observed_head_sha, 64),
            request.updated_at,
            case(
                (timer.observation.is_not(None) & observation.is_(None), ""),
                (draft.is_(None), None),
                (
                    binding == request.bound_commit_sha,
                    func.coalesce(bounded_text(connection, draft, 4096), ""),
                ),
                else_="",
            ),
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
            request.form["kind"].as_string().is_distinct_from("publication"),
        )
        .order_by(request.id)
        .limit(limit + 1)
    )
    if after is not None:
        statement = statement.where(request.id > after)
    rows = await connection.execute(statement)
    return tuple(ActionRecord(*row) for row in rows)


@dataclass(frozen=True, slots=True)
class PublicationRecord:
    node_id: str
    step: str
    observation: str
    simulated: bool = False
    personal: bool = False


async def read_publications(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    after: str | None,
    limit: int,
    lookup: str | None = None,
) -> tuple[PublicationRecord, ...]:
    timer, node, parent = wait.c, node_instance.c, run.c
    statement = (
        select(
            bounded_text(connection, node.id, 26),
            bounded_text(connection, node.node_path, 2048),
            bounded_text(connection, timer.observation, 8192),
            timer.kind == "simulation",
        )
        .select_from(
            wait.join(node_instance, timer.node_instance_id == node.id).join(
                run, node.run_id == parent.id
            )
        )
        .where(
            parent.namespace_id == namespace_id,
            parent.id == run_id,
            timer.id == node.id,
            timer.kind.in_(("publication", "simulation")),
            timer.status == "resolved",
        )
        .order_by(node.id)
        .limit(limit + 1)
    )
    if lookup is not None:
        statement = statement.where(
            timer.observation["intent_digest"].as_string() == lookup
        )
    if after is not None:
        statement = statement.where(node.id > after)
    rows = await connection.execute(statement)
    return tuple(PublicationRecord(*row) for row in rows)


async def read_personal_publications(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    after: str | None,
    limit: int,
    lookup: str | None,
) -> tuple[PublicationRecord, ...]:
    action, node = personal_publication_action.c, node_instance.c
    document = action.action_document.op("->")(literal("action"))
    statement = (
        select(
            node.id,
            node.node_path,
            bounded_text(connection, document, 8192),
            action.mode == "dry_run",
        )
        .select_from(
            personal_publication_action.join(
                node_instance, action.node_instance_id == node.id
            ).join(run, node.run_id == run.c.id)
        )
        .where(
            run.c.namespace_id == namespace_id,
            run.c.id == run_id,
            action.run_id == run_id,
        )
        .order_by(node.id)
        .limit(limit + 1)
    )
    if lookup is not None:
        statement = statement.where(action.intent_digest == lookup)
    if after is not None:
        statement = statement.where(node.id > after)
    return tuple(
        PublicationRecord(*row, personal=True)
        for row in await connection.execute(statement)
    )
