from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cron import DueCron
from kora.db.identifiers import Clock, IdentifierGenerator
from kora.db.tables import api_token, event, trigger_binding
from kora.db.team_authentication import TeamDirectory
from kora.db.tokens import REVOKED
from kora.db.transactions import writer_transaction
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.expiry_context import bounded_json
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.locks import TransitionLocks
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    StartAcceptance,
    StartWrite,
    accept_locked_start,
)
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_facts import ManualStartFacts
from kora.engine.start_records import MAX_PARAMS_BYTES, PreparedManualStartRequest
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject
from kora.protocols.authentication import Principal, TeamNamespaceGrant


class CronChanged(RuntimeError):
    pass


async def current_operator(
    connection: AsyncConnection,
    namespace_id: str,
    owner: str,
    token_id: str,
    clock: Clock,
    *,
    team: bool,
    lock: bool,
    managing: bool = False,
) -> Principal | None:
    if team:
        directory = TeamDirectory()
        if managing:
            permitted = await directory.permits_mutation(
                connection, owner, token_id, namespace_id, "operator", clock, lock=lock
            )
        else:
            permitted = await directory.permits_browser_start(
                connection, owner, namespace_id, lock=lock
            )
        if not permitted:
            return None
        membership = directory.membership.c
        viewer = (
            managing
            and await connection.scalar(
                select(membership.viewer).where(
                    membership.owner_id == owner,
                    membership.namespace_id == namespace_id,
                )
            )
            is True
        )
        grant = TeamNamespaceGrant(
            namespace_id=namespace_id,
            operator=True,
            viewer=viewer,
            editor=False,
            admin=False,
            transcripts=False,
            approve=False,
        )
        return Principal(
            kind="user",
            owner=owner,
            token_id=token_id,
            team_grants=(grant,),
            namespaces=(),
            approve=False,
            platform=False,
            runtime=None,
        )
    token = api_token.c
    statement = select(
        token.id.label("token_id"),
        token.owner,
        token.kind,
        token.namespaces,
        token.runtime,
        token.platform,
        token.approve,
        token.expires_at,
    ).where(
        token.id == token_id,
        token.owner == owner,
        token.kind == "user",
        token.platform.is_(True),
    )
    if lock:
        statement = statement.with_for_update(read=True)
    with await connection.execute(statement) as result:
        row = result.mappings().one_or_none()
    if row is None:
        return None
    values = dict(row)
    expires = values.pop("expires_at")
    if expires is not None:
        if expires == REVOKED or clock() >= expires:
            return None
        if lock:

            def valid() -> None:
                if clock() >= expires:
                    raise GraphAccountRejected()

            writer_transaction(connection).before_commit(valid)
    principal = Principal.model_validate(values)
    return (
        principal
        if permits(principal, namespace_id, NamespaceOperation.START)
        else None
    )


async def require_profile(
    writer: AsyncConnection, team: TeamExecution, namespace_id: str, graph_id: str
) -> None:
    def confirmed() -> None:
        if team.confirmed() is not True:
            raise GraphAccountRejected()

    confirmed()
    await GraphAccounts().require_for_skip(writer, namespace_id, graph_id, lock=True)
    writer_transaction(writer).before_commit(confirmed)


@dataclass(frozen=True)
class CronOccurrence:
    due: DueCron
    request: PreparedManualStartRequest
    version_id: str
    owner: str
    token_id: str
    team: TeamExecution | None
    identifiers: IdentifierGenerator
    clock: Clock
    next_after: Callable[[datetime], datetime]
    expires_at: datetime | None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    async def settle(
        self,
        writer: AsyncConnection,
        facts: ManualStartFacts | None,
        *,
        authorized: bool,
        deadline: float,
    ) -> bool:
        due, team = self.due, self.team
        run_id, event_id = self.identifiers.new(), self.identifiers.new()
        locks = TransitionLocks(writer)
        await locks.acquire_run(run_id)
        await locks.acquire_scopes(
            manual_start_scopes(due.namespace_id, due.graph_id), deadline=deadline
        )
        available = team is None or await team.available_for(
            writer, due.namespace_id, lock=True
        )
        now = self.clock()
        if now < due.fire_at:
            return False
        next_fire = self.next_after(now)
        if not await due.advance(
            writer,
            version_id=self.version_id,
            event_id=event_id,
            next_fire=next_fire,
            now=now,
        ):
            return False
        if self.expired(now):
            return await self.reject(writer, event_id, now, "deadline")
        principal = await current_operator(
            writer,
            due.namespace_id,
            self.owner,
            self.token_id,
            self.clock,
            team=team is not None,
            lock=True,
        )
        if not authorized or principal is None or not available:
            return await self.reject(writer, event_id, now, "forbidden")
        if team is not None:
            try:
                await require_profile(writer, team, due.namespace_id, due.graph_id)
            except GraphAccountRejected:
                return await self.reject(writer, event_id, now, "forbidden")
        if facts is None or facts.team is not team:
            return await self.reject(writer, event_id, now, "unavailable")

        def before_commit() -> None:
            current = self.clock()
            if not due.fire_at <= current < next_fire or self.expired(current):
                raise CronChanged()

        before_commit()
        writer_transaction(writer).before_commit(before_commit)
        start = StartWrite(
            principal, self.request, due.key(self.version_id), facts, run_id, now, due
        )
        result = await accept_locked_start(
            writer, locks, start, self.identifiers, event_id=event_id
        )
        if result.outcome in (AcceptanceOutcome.ACCEPTED, AcceptanceOutcome.SKIPPED):
            return True
        if result.outcome == AcceptanceOutcome.FULL:
            return await self.reject(writer, event_id, now, "run_backlog_full", result)
        if result.outcome == AcceptanceOutcome.REPLAYED:
            raise CronChanged()
        return await self.reject(writer, event_id, now, "unavailable")

    async def reject(
        self,
        writer: AsyncConnection,
        event_id: str,
        now: datetime,
        reason: str,
        capacity: StartAcceptance | None = None,
    ) -> bool:
        due = self.due
        payload: JsonObject = {
            "graph_id": due.graph_id,
            "binding_id": due.binding_id,
            "graph_version": self.version_id,
            "scheduled_at": due.fire_at.isoformat(),
            "occurrence_key": due.key(self.version_id),
            "request_digest": self.request.identity.request_digest,
            "reason": reason,
        }
        if capacity is not None:
            payload.update(
                scope={"kind": "namespace", "id": due.namespace_id},
                limit=capacity.limit,
                used=capacity.used,
            )
        await writer.execute(
            insert(event).values(
                id=event_id,
                namespace_id=due.namespace_id,
                kind="trigger.rejected",
                actor={"kind": "system", "component": "scheduler"},
                payload=payload,
                at=now,
                created_at=now,
                updated_at=now,
            )
        )
        return True


async def cron_event(
    reader: AsyncConnection, namespace_id: str, event_id: str
) -> tuple[str, datetime, str | None, object]:
    statement = select(
        event.c.kind, event.c.at, event.c.run_id, bounded_json(event.c.payload, 8192)
    ).where(event.c.id == event_id, event.c.namespace_id == namespace_id)
    with await reader.execute(statement) as result:
        kind, at, run_id, payload = result.one()
    return kind, at, run_id, payload


async def cron_row(
    reader: AsyncConnection, graph_id: str
) -> tuple[object, int, datetime | None, object, str | None] | None:
    fields = trigger_binding.c
    statement = select(
        bounded_json(fields.spec, MAX_PARAMS_BYTES * 4 + 8192),
        fields.binding_revision,
        fields.next_fire_at,
        bounded_json(fields.observation, 1024),
        fields.last_fired_key,
    ).where(fields.id == graph_id, fields.kind == "cron", fields.graph_id == graph_id)
    with await reader.execute(statement) as result:
        row = result.one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3], row[4]


async def save_cron(
    writer: AsyncConnection,
    graph_id: str,
    spec: JsonObject,
    revision: int,
    now: datetime,
    next_fire: datetime | None,
) -> None:
    values = {
        "spec": spec,
        "binding_revision": revision,
        "updated_at": now,
        "next_fire_at": next_fire,
    }
    if revision == 1:
        await writer.execute(
            insert(trigger_binding).values(
                id=graph_id, graph_id=graph_id, kind="cron", created_at=now, **values
            )
        )
    else:
        await writer.execute(
            update(trigger_binding)
            .where(trigger_binding.c.id == graph_id)
            .values(**values)
        )
