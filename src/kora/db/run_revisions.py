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
