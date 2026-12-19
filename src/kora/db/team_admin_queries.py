from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    event,
    graph_account_revision,
    namespace,
    team_identity,
    team_membership,
)
from kora.ir.json import JsonObject


@dataclass(frozen=True, slots=True)
class TeamMemberRow:
    owner_id: str
    enabled: bool
    viewer: bool
    operator: bool
    editor: bool
    admin: bool
    transcripts: bool
    approve: bool


@dataclass(frozen=True, slots=True)
class GraphAccountRevisionRow:
    revision: int
    enabled: bool


async def insert_team_audit_event(
    writer: AsyncConnection,
    identifiers: IdentifierGenerator,
    namespace_id: str,
    kind: str,
    actor: JsonObject,
    payload: JsonObject,
    now: datetime,
) -> None:
    """Append an audit event for a team administration mutation."""
    await writer.execute(
        insert(event).values(
            id=identifiers.new(),
            namespace_id=namespace_id,
            run_id=None,
            node_instance_id=None,
            attempt_id=None,
            kind=kind,
            actor=actor,
            payload=payload,
            at=now,
            created_at=now,
            updated_at=now,
        )
    )


async def lock_namespace(writer: AsyncConnection, namespace_id: str) -> None:
    """Acquire a row lock on the target namespace for membership mutations."""
    await writer.scalar(
        select(namespace.c.id).where(namespace.c.id == namespace_id).with_for_update()
    )


async def lock_team_identities(
    writer: AsyncConnection, owner_ids: tuple[str, ...]
) -> dict[str, bool]:
    """Lock team identities in deterministic ID order and return enabled states."""
    ordered = sorted(set(owner_ids))
    if not ordered:
        return {}
    rows = (
        await writer.execute(
            select(team_identity.c.id, team_identity.c.enabled)
            .where(team_identity.c.id.in_(ordered))
            .order_by(team_identity.c.id)
            .with_for_update()
        )
    ).all()
    return {str(row[0]): bool(row[1]) for row in rows}


async def has_other_enabled_admin(
    writer: AsyncConnection, namespace_id: str, excluded_owner_id: str
) -> bool:
    """Check whether another enabled admin exists in the namespace."""
    person, grant = team_identity.c, team_membership.c
    other = await writer.scalar(
        select(grant.owner_id)
        .select_from(team_membership.join(team_identity, grant.owner_id == person.id))
        .where(
            grant.namespace_id == namespace_id,
            grant.admin.is_(True),
            person.enabled.is_(True),
            grant.owner_id != excluded_owner_id,
        )
        .order_by(grant.owner_id)
        .limit(1)
        .with_for_update(read=True, of=team_identity)
    )
    return other is not None


async def list_namespace_members(
    reader: AsyncConnection, namespace_id: str, limit: int
) -> tuple[TeamMemberRow, ...]:
    """Return ordered memberships joined with identity status up to limit."""
    person, grant = team_identity.c, team_membership.c
    statement = (
        select(
            grant.owner_id,
            person.enabled,
            grant.viewer,
            grant.operator,
            grant.editor,
            grant.admin,
            grant.transcripts,
            grant.approve,
        )
        .select_from(team_membership.join(team_identity, grant.owner_id == person.id))
        .where(grant.namespace_id == namespace_id)
        .order_by(grant.owner_id)
        .limit(limit)
    )
    with await reader.execute(statement) as result:
        rows = result.mappings().all()
    return tuple(
        TeamMemberRow(
            owner_id=str(row["owner_id"]),
            enabled=bool(row["enabled"]),
            viewer=bool(row["viewer"]),
            operator=bool(row["operator"]),
            editor=bool(row["editor"]),
            admin=bool(row["admin"]),
            transcripts=bool(row["transcripts"]),
            approve=bool(row["approve"]),
        )
        for row in rows
    )


async def locked_membership_admin(
    writer: AsyncConnection,
    owner_id: str,
    namespace_id: str,
    *,
    of_membership: bool = False,
) -> bool | None:
    """Lock a membership row and return its admin flag if present."""
    statement = select(team_membership.c.admin).where(
        team_membership.c.owner_id == owner_id,
        team_membership.c.namespace_id == namespace_id,
    )
    statement = (
        statement.with_for_update(of=team_membership)
        if of_membership
        else statement.with_for_update()
    )
    existing = await writer.scalar(statement)
    return None if existing is None else bool(existing)


async def count_owner_memberships(writer: AsyncConnection, owner_id: str) -> int | None:
    """Count namespaces currently granted to an owner."""
    count = await writer.scalar(
        select(func.count())
        .select_from(team_membership)
        .where(team_membership.c.owner_id == owner_id)
    )
    return count if type(count) is int else None


async def insert_membership(
    writer: AsyncConnection,
    owner_id: str,
    namespace_id: str,
    flags: Mapping[str, bool],
    now: datetime,
) -> None:
    """Insert a new namespace membership row."""
    await writer.execute(
        insert(team_membership).values(
            owner_id=owner_id,
            namespace_id=namespace_id,
            viewer=flags["viewer"],
            operator=flags["operator"],
            editor=flags["editor"],
            admin=flags["admin"],
            transcripts=flags["transcripts"],
            approve=flags["approve"],
            created_at=now,
            updated_at=now,
        )
    )


async def update_membership(
    writer: AsyncConnection,
    owner_id: str,
    namespace_id: str,
    flags: Mapping[str, bool],
    now: datetime,
) -> None:
    """Update an existing namespace membership row."""
    await writer.execute(
        update(team_membership)
        .where(
            and_(
                team_membership.c.owner_id == owner_id,
                team_membership.c.namespace_id == namespace_id,
            )
        )
        .values(
            viewer=flags["viewer"],
            operator=flags["operator"],
            editor=flags["editor"],
            admin=flags["admin"],
            transcripts=flags["transcripts"],
            approve=flags["approve"],
            updated_at=now,
        )
    )


async def delete_membership(
    writer: AsyncConnection, owner_id: str, namespace_id: str
) -> None:
    """Delete a membership row for an owner in a namespace."""
    await writer.execute(
        delete(team_membership).where(
            team_membership.c.owner_id == owner_id,
            team_membership.c.namespace_id == namespace_id,
        )
    )


async def latest_graph_account_revision(
    reader: AsyncConnection, graph_id: str
) -> GraphAccountRevisionRow | None:
    """Return the latest revision and enabled state for a graph account."""
    row = (
        await reader.execute(
            select(
                graph_account_revision.c.revision,
                graph_account_revision.c.enabled,
            )
            .where(graph_account_revision.c.graph_id == graph_id)
            .order_by(graph_account_revision.c.revision.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return GraphAccountRevisionRow(revision=int(row[0]), enabled=bool(row[1]))


async def find_team_identity_id(
    writer: AsyncConnection, issuer: str, subject: str
) -> str | None:
    """Return the owner ID for an exact (issuer, subject) pair, if present."""
    existing = await writer.scalar(
        select(team_identity.c.id).where(
            team_identity.c.issuer == issuer,
            team_identity.c.subject == subject,
        )
    )
    return existing if type(existing) is str else None


async def insert_team_identity(
    writer: AsyncConnection,
    owner_id: str,
    issuer: str,
    subject: str,
    enabled: bool,
    now: datetime,
) -> None:
    """Insert a new team identity record."""
    await writer.execute(
        insert(team_identity).values(
            id=owner_id,
            issuer=issuer,
            subject=subject,
            enabled=enabled,
            created_at=now,
            updated_at=now,
        )
    )


async def update_team_identity_enabled(
    writer: AsyncConnection, owner_id: str, enabled: bool, now: datetime
) -> None:
    """Update the enabled status for a team identity."""
    await writer.execute(
        update(team_identity)
        .where(team_identity.c.id == owner_id)
        .values(enabled=enabled, updated_at=now)
    )
