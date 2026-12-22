from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import (
    experiment,
    experiment_action,
    experiment_ticket,
    team_identity,
    team_membership,
)


@dataclass(frozen=True, slots=True)
class SeriesRow:
    id: str
    graph_id: str
    number: int
    prompt_digest: str
    digest: str
    document: str
    state: Literal[
        "open", "paused", "full", "stopped", "critical", "stale", "limit", "closed"
    ]
    assigned: int
    sequence: int
    report: str | None
    report_digest: str | None


@dataclass(frozen=True, slots=True)
class Ticket:
    id: str
    series_id: str
    slot: int
    run_id: str
    actor_id: str
    credential_id: str
    ticket_digest: str
    source_digest: str
    arm: Literal["A", "B"]
    assigned_at: datetime
    evidence: str | None


@dataclass(frozen=True, slots=True)
class Saved:
    key_digest: str
    series_id: str
    number: int
    actor_id: str
    action: str
    request_digest: str
    receipt: str
    digest: str


@dataclass(frozen=True, slots=True)
class Store:
    connection: AsyncConnection
    graph_id: str

    async def qualifications(
        self, namespace: str, maker: str, reviewer: str, *, lock: bool
    ) -> tuple[tuple[str, datetime, datetime], ...]:
        person, grant = team_identity.c, team_membership.c
        statement = (
            select(
                person.id,
                person.updated_at,
                grant.updated_at,
                person.enabled,
                grant.viewer,
                grant.transcripts,
                grant.editor,
                grant.approve,
            )
            .join(team_membership, grant.owner_id == person.id)
            .where(person.id.in_((maker, reviewer)), grant.namespace_id == namespace)
            .order_by(person.id)
        )
        if lock:
            statement = statement.with_for_update(read=True)
        rows = await self.connection.execute(statement)
        return tuple(
            (owner, changed, granted)
            for owner, changed, granted, enabled, view, read, edit, approve in rows
            if enabled and view and read and (edit if owner == maker else approve)
        )

    async def series(
        self, *, prompt: str | None = None, identity: str | None = None
    ) -> SeriesRow | None:
        s = experiment.c
        statement = select(experiment).where(s.graph_id == self.graph_id)
        if prompt is not None:
            statement = statement.where(s.prompt_digest == prompt)
        if identity is not None:
            statement = statement.where(s.id == identity)
        row = (
            await self.connection.execute(statement.order_by(s.number.desc()).limit(1))
        ).one_or_none()
        return SeriesRow(*row) if row else None

    async def create(self, row: SeriesRow) -> None:
        await self.connection.execute(insert(experiment).values(**asdict(row)))

    async def update(self, row: SeriesRow) -> None:
        await self.connection.execute(
            update(experiment)
            .where(experiment.c.id == row.id, experiment.c.graph_id == self.graph_id)
            .values(
                state=row.state,
                assigned=row.assigned,
                sequence=row.sequence,
                report=row.report,
                report_digest=row.report_digest,
            )
        )

    async def tickets(self, identity: str) -> tuple[Ticket, ...]:
        t = experiment_ticket.c
        rows = await self.connection.execute(
            select(experiment_ticket)
            .where(t.series_id == identity)
            .order_by(t.slot)
            .limit(49)
        )
        return tuple(Ticket(*row) for row in rows)

    async def used(self, digest: str) -> bool:
        return (
            await self.connection.scalar(
                select(experiment_ticket.c.id).where(
                    experiment_ticket.c.ticket_digest == digest
                )
            )
            is not None
        )

    async def assignment(self, run_id: str) -> Ticket | None:
        row = (
            await self.connection.execute(
                select(experiment_ticket).where(experiment_ticket.c.run_id == run_id)
            )
        ).one_or_none()
        return Ticket(*row) if row else None

    async def assign(self, ticket: Ticket) -> None:
        await self.connection.execute(
            insert(experiment_ticket).values(**asdict(ticket))
        )

    async def seal(self, ticket: Ticket, digest: str) -> None:
        t = experiment_ticket.c
        await self.connection.execute(
            update(experiment_ticket)
            .where(t.id == ticket.id, t.evidence.is_(None))
            .values(evidence=digest)
        )

    async def lookup(self, key: str) -> Saved | None:
        row = (
            await self.connection.execute(
                select(experiment_action).where(experiment_action.c.key_digest == key)
            )
        ).one_or_none()
        return Saved(*row) if row else None

    async def history(self, identity: str) -> tuple[Saved, ...]:
        a = experiment_action.c
        rows = await self.connection.execute(
            select(experiment_action)
            .where(a.series_id == identity)
            .order_by(a.number)
            .limit(257)
        )
        return tuple(Saved(*row) for row in rows)

    async def record(self, entry: Saved) -> None:
        await self.connection.execute(insert(experiment_action).values(**asdict(entry)))
