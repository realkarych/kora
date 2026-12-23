from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import JSON, cast, delete, insert, select, type_coerce, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.release_candidates import StoredCandidate
from kora.db.tables import (
    NON_TERMINAL_ATTEMPT_STATUSES,
    attempt,
    eval_action,
    eval_job,
    eval_observation,
    eval_plan,
    eval_suite,
    event,
    graph_version,
    namespace,
    node_instance,
    release_candidate,
    run,
    run_account,
)
from kora.db.types import SQLITE, JsonObject, as_json_value

State = Literal[
    "proposed",
    "confirmed",
    "running",
    "stopping",
    "finished",
    "rejected",
    "released",
    "rolled_back",
]
Stop = Literal["cancelled", "timeout", "stale", "limit"]


@dataclass(frozen=True, slots=True)
class Summary:
    id: str
    number: int
    revision: int
    candidate_id: str
    state: State
    digest: str


@dataclass(frozen=True, slots=True)
class PlanRecord(Summary):
    trial_id: str
    document: str
    reviewer_id: str | None
    operator_id: str | None
    credential_id: str | None
    started_at: datetime | None
    finished_at: datetime | None
    stop_reason: Stop | None


@dataclass(frozen=True, slots=True)
class SavedAction:
    plan_id: str
    actor_id: str
    action: str
    request_digest: str
    receipt: str


@dataclass(frozen=True, slots=True)
class Slot:
    slot: int
    run_id: str
    evidence: str | None


@dataclass(frozen=True, slots=True)
class Claim:
    plan_id: str
    slot: int
    graph_version_id: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class Parent:
    status: str
    graph_id: str
    graph_version_id: str
    idempotency_key: str
    created_at: datetime
    finished_at: datetime | None
    retention_version: int | None
    retention: object
    revision: int
    account_graph: str


@dataclass(frozen=True, slots=True)
class Version:
    number: int
    source_digest: str
    deployment_digest: str


@dataclass(frozen=True, slots=True)
class Store:
    connection: AsyncConnection
    graph_id: str

    async def plans(self) -> tuple[Summary, ...]:
        p = eval_plan.c
        rows = await self.connection.execute(
            select(p.id, p.number, p.revision, p.candidate_id, p.state, p.digest)
            .where(p.graph_id == self.graph_id)
            .order_by(p.number.desc())
            .limit(32)
        )
        return tuple(Summary(*row) for row in rows)

    async def startable(
        self, ids: tuple[str, ...], as_of: str, account_revision: int
    ) -> frozenset[str]:
        if not ids:
            return frozenset()
        p = eval_plan.c
        document = (
            type_coerce(p.document, JSON)
            if self.connection.dialect.name == SQLITE
            else cast(p.document, JSON)
        )
        rows = await self.connection.scalars(
            select(p.id).where(
                p.graph_id == self.graph_id,
                p.id.in_(ids),
                document["expires_at"].as_string() > as_of,
                document["account_revision"].as_integer() == account_revision,
            )
        )
        return frozenset(rows)

    async def plan(self, identity: str) -> PlanRecord | None:
        row = (
            (
                await self.connection.execute(
                    select(eval_plan).where(
                        eval_plan.c.graph_id == self.graph_id,
                        eval_plan.c.id == identity,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return PlanRecord(**{k: v for k, v in row.items() if k != "graph_id"})

    async def candidate(self, identity: str) -> tuple[StoredCandidate, str] | None:
        row = (
            (
                await self.connection.execute(
                    select(release_candidate).where(
                        release_candidate.c.id == identity,
                        release_candidate.c.graph_id == self.graph_id,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        fields = dict(row)
        ir = fields.pop("ir")
        return StoredCandidate(**fields), ir

    async def version(self, identity: str, status: str) -> Version | None:
        v = graph_version.c
        row = (
            await self.connection.execute(
                select(v.number, v.source_digest, v.deployment_digest).where(
                    v.graph_id == self.graph_id, v.id == identity, v.status == status
                )
            )
        ).one_or_none()
        return Version(*row) if row is not None else None

    async def active_plan(self) -> str | None:
        return await self.connection.scalar(
            select(eval_job.c.plan_id).where(eval_job.c.graph_id == self.graph_id)
        )

    async def proposed(self, identity: str, revision: int) -> bool:
        return (
            await self.connection.scalar(
                select(eval_plan.c.id).where(
                    eval_plan.c.candidate_id == identity,
                    eval_plan.c.revision == revision,
                )
            )
            is not None
        )

    async def suite_owner(self, digest: str, author: str | None = None) -> str | None:
        owner = await self.connection.scalar(
            select(eval_suite.c.author_id).where(
                eval_suite.c.graph_id == self.graph_id, eval_suite.c.digest == digest
            )
        )
        if owner is None and author:
            await self.connection.execute(
                insert(eval_suite).values(
                    graph_id=self.graph_id, digest=digest, author_id=author
                )
            )
            return author
        return owner

    async def propose(
        self,
        identity: str,
        number: int,
        revision: int,
        candidate: str,
        digest: str,
        document: str,
    ) -> None:
        await self.connection.execute(
            insert(eval_plan).values(
                id=identity,
                graph_id=self.graph_id,
                number=number,
                revision=revision,
                candidate_id=candidate,
                trial_id=identity,
                digest=digest,
                document=document,
                state="proposed",
            )
        )

    async def transition(
        self,
        identity: str,
        state: State,
        *,
        reviewer: str | None = None,
        operator: str | None = None,
        credential: str | None = None,
        at: datetime | None = None,
        stop: Stop | None = None,
    ) -> None:
        change = (
            update(eval_plan)
            .where(eval_plan.c.id == identity, eval_plan.c.graph_id == self.graph_id)
            .values(state=state)
        )
        if state == "confirmed":
            change = change.values(reviewer_id=reviewer)
        if state == "running":
            await self.connection.execute(
                insert(eval_job).values(graph_id=self.graph_id, plan_id=identity)
            )
            change = change.values(
                started_at=at, operator_id=operator, credential_id=credential
            )
        if state == "stopping":
            change = change.values(stop_reason=stop)
        if state == "finished":
            await self.connection.execute(
                delete(eval_job).where(
                    eval_job.c.graph_id == self.graph_id, eval_job.c.plan_id == identity
                )
            )
            change = change.values(finished_at=at, stop_reason=stop)
        if state == "released":
            await self.connection.execute(
                update(graph_version)
                .where(
                    graph_version.c.graph_id == self.graph_id,
                    graph_version.c.id == identity,
                    graph_version.c.status == "trial",
                )
                .values(status="active", updated_at=at)
            )
        await self.connection.execute(change)

    async def action(self, key: str) -> SavedAction | None:
        a = eval_action.c
        row = (
            await self.connection.execute(
                select(
                    a.plan_id, a.actor_id, a.action, a.request_digest, a.receipt
                ).where(a.graph_id == self.graph_id, a.key == key)
            )
        ).one_or_none()
        return SavedAction(*row) if row is not None else None

    async def receipts(self, identity: str) -> tuple[str, ...]:
        a = eval_action.c
        return tuple(
            await self.connection.scalars(
                select(a.receipt)
                .where(a.graph_id == self.graph_id, a.plan_id == identity)
                .order_by(a.number)
                .limit(7)
            )
        )

    async def release(self, identity: str) -> str | None:
        a = eval_action.c
        return await self.connection.scalar(
            select(a.receipt).where(
                a.graph_id == self.graph_id,
                a.plan_id == identity,
                a.action == "release",
            )
        )

    async def record(self, key: str, saved: SavedAction) -> None:
        a = eval_action.c
        number = await self.connection.scalar(
            select(a.number)
            .where(a.graph_id == self.graph_id)
            .order_by(a.number.desc())
            .limit(1)
        )
        await self.connection.execute(
            insert(eval_action).values(
                graph_id=self.graph_id,
                key=key,
                number=(number or 0) + 1,
                plan_id=saved.plan_id,
                actor_id=saved.actor_id,
                action=saved.action,
                request_digest=saved.request_digest,
                receipt=saved.receipt,
            )
        )


async def slots(connection: AsyncConnection, identity: str) -> tuple[Slot, ...]:
    o = eval_observation.c
    rows = await connection.execute(
        select(o.slot, o.run_id, o.evidence)
        .where(o.plan_id == identity)
        .order_by(o.slot)
        .limit(17)
    )
    return tuple(Slot(*row) for row in rows)


async def save_slot(
    writer: AsyncConnection, identity: str, slot: int, run_id: str
) -> None:
    await writer.execute(
        insert(eval_observation).values(plan_id=identity, slot=slot, run_id=run_id)
    )


async def seal(writer: AsyncConnection, run_id: str, evidence: str) -> None:
    await writer.execute(
        update(eval_observation)
        .where(
            eval_observation.c.run_id == run_id, eval_observation.c.evidence.is_(None)
        )
        .values(evidence=evidence)
    )


async def parent(
    connection: AsyncConnection, scope: str, identity: str
) -> Parent | None:
    r = run.c
    row = (
        await connection.execute(
            select(
                r.status,
                r.graph_id,
                r.graph_version_id,
                r.idempotency_key,
                r.created_at,
                r.finished_at,
                r.retention_version,
                r.retention,
                run_account.c.revision,
                run_account.c.graph_id,
            )
            .join(run_account, run_account.c.run_id == r.id)
            .where(r.id == identity, r.namespace_id == scope)
        )
    ).one_or_none()
    return Parent(*row) if row else None


async def event_count(connection: AsyncConnection, identity: str, limit: int) -> int:
    return len(
        (
            await connection.scalars(
                select(event.c.id).where(event.c.run_id == identity).limit(limit + 1)
            )
        ).all()
    )


async def claim(connection: AsyncConnection, graph: str, run_id: str) -> Claim | None:
    o = eval_observation.c
    row = (
        await connection.execute(
            select(o.plan_id, o.slot, run.c.graph_version_id, run.c.idempotency_key)
            .select_from(
                eval_observation.join(eval_job, eval_job.c.plan_id == o.plan_id).join(
                    run, run.c.id == o.run_id
                )
            )
            .where(
                o.run_id == run_id,
                eval_job.c.graph_id == graph,
                run.c.graph_id == graph,
                o.evidence.is_(None),
            )
        )
    ).one_or_none()
    return Claim(*row) if row else None


async def first_attempt_only(connection: AsyncConnection, identity: str) -> bool:
    numbers = await connection.scalars(
        select(attempt.c.number)
        .join(node_instance, node_instance.c.id == attempt.c.node_instance_id)
        .where(node_instance.c.run_id == identity)
        .limit(2)
    )
    return tuple(numbers) in ((), (1,))


async def unsettled(connection: AsyncConnection, identity: str) -> bool:
    return (
        await connection.scalar(
            select(attempt.c.id)
            .join(node_instance, node_instance.c.id == attempt.c.node_instance_id)
            .where(
                node_instance.c.run_id == identity,
                attempt.c.status.in_(NON_TERMINAL_ATTEMPT_STATUSES),
            )
            .limit(1)
        )
        is not None
    )


async def policy_document(connection: AsyncConnection, scope: str) -> JsonObject:
    data = as_json_value(
        await connection.scalar(
            select(namespace.c.policy).where(namespace.c.id == scope)
        )
    )
    if not isinstance(data, dict):
        raise ValueError("invalid policy")
    return data
