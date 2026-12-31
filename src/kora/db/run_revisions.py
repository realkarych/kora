from datetime import datetime

from sqlalchemy import CheckConstraint, Column, ForeignKey, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import SchemaItem

from kora.db.graph_preparation_v1 import ascii_predicate
from kora.db.types import POSTGRESQL, SQLITE, UtcTimestamp, collated_text
from kora.ir.agent_workspace import commit_id, project_name, revision_name

RUNTIME_FOUNDATIONS_REVISION = "runtime_foundations_0048"


def revision_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("run_id", collated_text(26), ForeignKey("run.id"), primary_key=True),
        Column("repo", collated_text(64), primary_key=True),
        Column("requested_ref", collated_text(512), nullable=False),
        Column("resolved_rev", collated_text(64), nullable=False),
        Column("resolved_at", UtcTimestamp(), nullable=False),
        CheckConstraint(
            ascii_predicate(SQLITE, "resolved_rev", "0-9a-f", "IN (40, 64)"),
            name="resolved_rev_domain",
        ).ddl_if(dialect=SQLITE),
        CheckConstraint(
            "resolved_rev !~ '[^0-9a-f]'", name="resolved_rev_domain"
        ).ddl_if(dialect=POSTGRESQL),
        CheckConstraint(
            "octet_length(resolved_rev) IN (40, 64)", name="resolved_rev_size"
        ).ddl_if(dialect=POSTGRESQL),
    )


class RevisionUnavailable(ValueError):
    pass


async def read_revision(
    connection: AsyncConnection, run_id: str, repo: str, requested_ref: str
) -> str | None:
    from kora.db.tables import run_repository_revision

    columns = run_repository_revision.c
    row = (
        await connection.execute(
            select(columns.requested_ref, columns.resolved_rev).where(
                columns.run_id == run_id, columns.repo == repo
            )
        )
    ).one_or_none()
    if row is None:
        return None
    if (
        row[0] != requested_ref
        or not isinstance(row[1], str)
        or not commit_id(row[1])
        or commit_id(requested_ref)
        and row[1] != requested_ref
    ):
        raise RevisionUnavailable()
    return row[1]


async def pin_revision(
    connection: AsyncConnection,
    run_id: str,
    repo: str,
    requested_ref: str,
    resolved_rev: str,
    now: datetime,
) -> str:
    from kora.db.tables import run_repository_revision

    if (
        not project_name(repo)
        or not revision_name(requested_ref)
        or not commit_id(resolved_rev)
        or commit_id(requested_ref)
        and resolved_rev != requested_ref
    ):
        raise RevisionUnavailable()
    create = postgres_insert if connection.dialect.name == POSTGRESQL else sqlite_insert
    await connection.execute(
        create(run_repository_revision)
        .values(
            run_id=run_id,
            repo=repo,
            requested_ref=requested_ref,
            resolved_rev=resolved_rev,
            resolved_at=now,
        )
        .on_conflict_do_nothing(index_elements=["run_id", "repo"])
    )
    winner = await read_revision(connection, run_id, repo, requested_ref)
    if winner is None:
        raise RevisionUnavailable()
    return winner


async def prunable_worktree_attempts(
    reader: AsyncConnection,
    *,
    before: datetime,
    now: datetime,
    after: tuple[str, str] | None = None,
    limit: int = 128,
) -> list[tuple[str, str, str, str, str | None]]:
    from kora.db.tables import (
        approval_request,
        attempt,
        attempt_patch,
        node_instance,
        run,
        run_repository_revision,
        run_review,
        wait,
    )

    nodes = node_instance.alias()
    other_attempt = attempt.alias()
    run_nodes = select(nodes.c.id).where(nodes.c.run_id == run.c.id).correlate(run)
    revision = run_repository_revision
    terminal = ("succeeded", "failed", "cancelled")
    query = (
        select(
            attempt.c.id,
            revision.c.repo,
            revision.c.requested_ref,
            revision.c.resolved_rev,
            attempt_patch.c.sha256,
        )
        .select_from(
            run.join(revision, revision.c.run_id == run.c.id)
            .join(node_instance, node_instance.c.run_id == run.c.id)
            .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
            .outerjoin(attempt_patch, attempt_patch.c.attempt_id == attempt.c.id)
        )
        .where(
            run.c.status.in_(terminal),
            run.c.finished_at <= before,
            attempt.c.status.in_(terminal),
            attempt.c.recovery_required.is_(False),
            attempt.c.finished_at <= before,
            ~select(nodes.c.id)
            .where(
                nodes.c.run_id == run.c.id,
                nodes.c.status.not_in((*terminal, "skipped", "upstream_failed")),
            )
            .exists(),
            ~select(other_attempt.c.id)
            .where(
                other_attempt.c.node_instance_id.in_(run_nodes),
                other_attempt.c.status.not_in(terminal)
                | other_attempt.c.recovery_required.is_(True),
            )
            .exists(),
            ~select(wait.c.id)
            .where(wait.c.node_instance_id.in_(run_nodes), wait.c.status == "open")
            .exists(),
            ~select(approval_request.c.id)
            .where(
                approval_request.c.node_instance_id.in_(run_nodes),
                approval_request.c.status == "pending",
            )
            .exists(),
            ~select(run_review.c.run_id)
            .where(
                run_review.c.run_id == run.c.id,
                run_review.c.document.is_(None),
                run_review.c.expires_at.is_(None) | (run_review.c.expires_at > now),
            )
            .exists(),
        )
        .order_by(attempt.c.id, revision.c.repo)
        .limit(limit)
    )
    if after is not None:
        last, name = after
        query = query.where(
            (attempt.c.id > last) | ((attempt.c.id == last) & (revision.c.repo > name))
        )
    return [
        (row[0], row[1], row[2], row[3], row[4])
        for row in (await reader.execute(query)).all()
    ]
