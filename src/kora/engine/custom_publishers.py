import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Generic, Literal, Self, TypeVar

from pydantic import model_validator
from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database
from kora.db.cost_reads import bounded_text
from kora.db.identifiers import Clock
from kora.db.tables import node_instance, run, wait
from kora.db.transactions import writer_transaction
from kora.engine.bound_approval import BoundApprovalConflict, PublicationStage
from kora.engine.locks import TransitionLocks
from kora.engine.publication_authority import (
    guard_publication,
    preflight,
    review_question,
)
from kora.ir.inbox import InboxStep
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Instant, Sha256
from kora.protocols.publisher import (
    Grant,
    PublicationIntent,
    PublisherCatalog,
    PublisherRefused,
    PublisherReply,
    RepositoryTarget,
    ServicePublisher,
    TelegramTarget,
    VcsPublisher,
)

RESERVATION_LIFETIME = timedelta(minutes=1)
Operation = Literal["publish", "create", "lookup"]
PublicationProgress = bool | Literal["pending"] | None
Result = TypeVar("Result")


def next_operation(stage: PublicationStage | None, *, vcs: bool) -> Operation | None:
    if stage is None:
        return "publish" if vcs else "create"
    if stage == "published" and vcs:
        return "create"
    if stage in ("creating", "lookup"):
        return "lookup"
    return None


def outcome_stage(operation: Operation, status: str) -> PublicationStage:
    if operation == "publish" and status == "published":
        return "published"
    if operation == "create" and status == "unknown":
        return "lookup"
    return "closed"


async def invoke(
    publisher: VcsPublisher[Result] | ServicePublisher[Result], operation: Operation
) -> Result:
    if operation == "lookup":
        return await publisher.lookup_readonly()
    if isinstance(publisher, VcsPublisher):
        if operation == "publish":
            return await publisher.publish_ref()
        return await publisher.create_request()
    if operation != "create":
        raise BoundApprovalConflict("invalid publication phase")
    return await publisher.publish_once()


@dataclass(frozen=True, slots=True, repr=False)
class Dispatch(Generic[Result]):
    write_until: datetime | None
    operation: Operation
    perform: Callable[[], Awaitable[Result]]
    record: Callable[[AsyncConnection, Result], Awaitable[None]]
    unknown: Result


async def dispatch(
    database: Database,
    run_id: str,
    clock: Clock,
    deadline: float,
    stopped: Callable[[], bool],
    reserve: Callable[[AsyncConnection], Awaitable[Dispatch[Result] | bool | None]],
) -> bool | None:
    """Commit the reservation before I/O and lock the run to record its receipt."""
    loop = asyncio.get_running_loop()

    def unavailable(until: datetime | None) -> bool:
        return (
            stopped()
            or loop.time() >= deadline
            or (until is not None and clock() >= until)
        )

    if unavailable(None):
        return False
    async with database.transaction(admission_deadline=deadline) as writer:
        if not await TransitionLocks(writer).acquire_run(run_id, wait=False):
            return False
        work = await reserve(writer)
        if not isinstance(work, Dispatch):
            return work

        def check_reservation() -> None:
            if unavailable(work.write_until):
                raise BoundApprovalConflict("publication interrupted before commit")

        writer_transaction(writer).before_commit(check_reservation)
    if unavailable(work.write_until):
        return False
    try:
        async with asyncio.timeout_at(deadline):
            outcome = await work.perform()
    except TimeoutError:
        if work.operation != "lookup":
            return False
        outcome = work.unknown
    async with database.transaction() as writer:
        await TransitionLocks(writer).acquire_run(run_id)
        await work.record(writer, outcome)
    return True


class PublicationState(BoundaryModel):
    version: Literal[1] = 1
    intent: PublicationIntent
    intent_digest: Sha256
    stage: PublicationStage
    observed_at: Instant
    reply: PublisherReply

    @model_validator(mode="after")
    def validate_receipt(self) -> Self:
        status = self.reply.status
        if (
            self.intent_digest != self.intent.digest()
            or self.stage in ("publishing", "published")
            and not isinstance(self.intent.target, RepositoryTarget)
            or (self.stage == "published") != (status == "published")
            or self.stage not in ("closed", "published")
            and status != "unknown"
            or status == "observed"
            and isinstance(self.intent.target, TelegramTarget)
        ):
            raise PublisherRefused()
        self.reply.verify(self.intent, status)
        return self


async def publication_state(
    connection: AsyncConnection, node_id: str
) -> PublicationState | None:
    row = (
        await connection.execute(
            select(bounded_text(connection, wait.c.observation, 8192)).where(
                wait.c.id == node_id,
                wait.c.node_instance_id == node_id,
                wait.c.kind == "publication",
                wait.c.status == "resolved",
            )
        )
    ).one_or_none()
    if row is None:
        return None
    state = PublicationState.model_validate_json(row[0])
    if state.intent.node_id != node_id:
        raise PublisherRefused()
    return state


async def _save(
    writer: AsyncConnection, state: PublicationState, *, new: bool = False
) -> None:
    key = state.intent.node_id
    document = state.model_dump(mode="json")
    if new:
        await writer.execute(
            wait.insert().values(
                id=key,
                node_instance_id=key,
                kind="publication",
                status="resolved",
                observation=document,
                created_at=state.observed_at,
                updated_at=state.observed_at,
            )
        )
    else:
        saved = await writer.scalar(
            update(wait)
            .where(
                wait.c.id == key,
                wait.c.node_instance_id == key,
                wait.c.kind == "publication",
                wait.c.status == "resolved",
            )
            .values(observation=document, updated_at=state.observed_at)
            .returning(wait.c.id)
        )
        if saved != key:
            raise BoundApprovalConflict("publication reservation changed")


async def advance_publication(
    database: Database,
    catalog: PublisherCatalog,
    intent: PublicationIntent,
    payload: bytes,
    clock: Clock,
    deadline: float,
    stopped: Callable[[], bool],
    *,
    recovery_only: bool = False,
) -> bool | None:
    """Advance one privileged operation for a pinned, checked result."""
    intent = PublicationIntent.model_validate_json(intent.model_dump_json())
    digest = intent.digest()
    unknown = PublisherReply(intent_digest=digest, status="unknown")

    def state(stage: PublicationStage, reply: PublisherReply) -> PublicationState:
        return PublicationState(
            intent=intent,
            intent_digest=digest,
            stage=stage,
            observed_at=clock(),
            reply=reply,
        )

    async def reserve(
        writer: AsyncConnection,
    ) -> Dispatch[PublisherReply] | bool | None:
        binding = catalog.preflight(intent.grant)
        if binding.target != intent.target:
            raise PublisherRefused()
        previous = await publication_state(writer, intent.node_id)
        stage = previous.stage if previous else None
        vcs = isinstance(intent.target, RepositoryTarget)
        if previous is not None:
            if previous.intent_digest != digest:
                raise PublisherRefused()
            if stage == "closed":
                return None
            if stage in ("publishing", "creating"):
                if clock() - previous.observed_at < RESERVATION_LIFETIME:
                    return False
                if stage == "publishing":
                    await _save(writer, state("closed", unknown))
                    return True
        operation = next_operation(stage, vcs=vcs)
        if operation is None:
            raise PublisherRefused()
        until = None
        if operation == "lookup":
            if sha256(payload).hexdigest() != intent.artifact_digest:
                raise PublisherRefused()
            if isinstance(intent.target, TelegramTarget):
                await _save(writer, state("closed", unknown))
                return True
        else:
            if recovery_only:
                return False
            expiry = await guard_publication(writer, intent, payload)
            until = clock() + RESERVATION_LIFETIME
            if expiry is not None:
                until = min(until, expiry)
            if clock() >= until:
                raise PublisherRefused()
        reserved = state(
            "lookup"
            if operation == "lookup"
            else "publishing"
            if operation == "publish"
            else "creating",
            unknown,
        )
        await _save(writer, reserved, new=previous is None)

        async def perform() -> PublisherReply:
            try:
                publisher = binding.prepare(intent.model_copy(deep=True), payload)
                if (
                    isinstance(publisher, VcsPublisher) != vcs
                    or isinstance(publisher, ServicePublisher) == vcs
                ):
                    return unknown
                response = await invoke(publisher, operation)
                reply = PublisherReply.model_validate(response, strict=True)
                expected = {
                    "publish": "published",
                    "create": "created",
                    "lookup": "observed",
                }[operation]
                reply.verify(intent, expected)
                if operation == "lookup" and reply.status != "observed":
                    return unknown
                return reply
            except TimeoutError:
                raise
            except (ValueError, OSError):
                return unknown

        async def record(connection: AsyncConnection, outcome: PublisherReply) -> None:
            if await publication_state(connection, intent.node_id) != reserved:
                raise BoundApprovalConflict("publication changed during dispatch")
            following = outcome_stage(operation, outcome.status)
            if isinstance(intent.target, TelegramTarget):
                following = "closed"
            await _save(connection, state(following, outcome))

        return Dispatch(until, operation, perform, record, unknown)

    return await dispatch(database, intent.run_id, clock, deadline, stopped, reserve)


@dataclass(frozen=True, slots=True, repr=False)
class PublicationPlan:
    grant: Grant
    deployment_digest: str
    catalog: PublisherCatalog
    checked_result: Callable[[str, str], Awaitable[tuple[PublicationIntent, bytes]]]

    async def check(self, connection: AsyncConnection) -> None:
        await preflight(
            connection,
            self.catalog,
            self.grant,
            deployment_digest=self.deployment_digest,
        )

    def review_step(self, step: InboxStep) -> InboxStep:
        if step.name != self.grant.step:
            return step
        target = self.catalog.preflight(self.grant).target
        if (
            isinstance(target, RepositoryTarget)
            or not target.require_approval
            or step.question != f"Publish to {target.name}?"
        ):
            raise PublisherRefused()
        return InboxStep(step.agent, step.name, review_question(target))

    async def advance(
        self,
        database: Database,
        run_id: str,
        clock: Clock,
        deadline: float,
        stopped: Callable[[], bool],
    ) -> PublicationProgress:
        grant, node = self.grant, node_instance.c
        async with database.read_snapshot(deadline=deadline) as reader:
            row = (
                await reader.execute(
                    select(node.id, run.c.status, run.c.needs_scheduling)
                    .outerjoin_from(
                        run,
                        node_instance,
                        and_(
                            node.run_id == run.c.id,
                            node.top_level.is_(True),
                            node.node_path == grant.step,
                            node.status == "succeeded",
                        ),
                    )
                    .where(
                        run.c.id == run_id,
                        run.c.namespace_id == grant.namespace_id,
                        run.c.graph_id == grant.graph_id,
                        run.c.graph_version_id == grant.graph_version_id,
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            key, status, scheduled = row
            if key is None:
                return "pending" if status in ("pending", "running") else None
            previous = await publication_state(reader, key)
            if previous is not None and previous.stage == "closed":
                return None
            recovery_only = previous is not None and previous.stage in (
                "publishing",
                "creating",
                "lookup",
            )
            if not recovery_only:
                if status not in ("running", "succeeded") or not scheduled:
                    return None
                await self.check(reader)
        if stopped():
            return False
        async with asyncio.timeout_at(deadline):
            intent, payload = await self.checked_result(run_id, key)
        if intent.grant != grant or intent.run_id != run_id or intent.node_id != key:
            raise PublisherRefused()
        return await advance_publication(
            database,
            self.catalog,
            intent,
            payload,
            clock,
            deadline,
            stopped,
            recovery_only=recovery_only,
        )
