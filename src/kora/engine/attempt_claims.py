import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Literal

from sqlalchemy import and_, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_source_values import (
    ClaimSourcesRejected,
    ClaimWriterFailed,
    prepare_claim_sources,
)
from kora.db.claim_sources import ClaimSourceReadLimits
from kora.db.claim_sources_v1 import SOURCE_FIELDS
from kora.db.first_claim_basis import (
    first_claim_basis_available,
    insert_first_claim_basis,
    read_first_claim_basis,
)
from kora.db.grant_history import (
    GrantHistoryRejected,
    HistoryReadLimits,
    HistoryScope,
    read_history_rows,
)
from kora.db.tables import attempt, attempt_dispatcher, event, namespace, node_instance
from kora.db.transactions import writer_transaction
from kora.db.types import POSTGRESQL, normalise_timestamp
from kora.db.worker_claims import claim_row, worker_slot_available
from kora.engine.claim_context import (
    ClaimAccessRejected,
    ClaimAttempt,
    ClaimIncarnation,
    ClaimQuery,
    ClaimTarget,
    claim_record,
    claim_target,
    claim_worker,
)
from kora.engine.claim_selection import ClaimDelivery, SelectedClaim
from kora.engine.claim_snapshot import claim_inputs_current
from kora.engine.claim_sources import (
    recheck_claim_source_revision,
    update_claim_sources,
)
from kora.engine.claim_timing import (
    ClaimDeadlineCrossed,
    first_claim_deadline,
    prepare_claim_timeout,
)
from kora.engine.deadline_records import (
    DeadlineRecordRejected,
    RecordedDeadlineBinding,
    deadline_document,
    prepare_deadline_record,
)
from kora.engine.expiry import (
    observe_claim_attempt_expiry,
    record_attempt_expiry,
    record_run_expiry,
)
from kora.engine.expiry_context import (
    ACTIVE_ATTEMPT_STATUSES,
    ExpiryContext,
    ExpiryFailed,
)
from kora.engine.grant_history import append_grant, save_history_batch
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.lease_recovery import (
    LeaseState,
    close_undispatched_attempt,
    closed_reporting_lease,
    recover_expired_lease,
)
from kora.engine.locks import COMPONENT
from kora.engine.team_execution import TeamExecution
from kora.engine.writer_mode import postgres_transaction_is_writable
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import clear_exception_details, raise_safe
from kora.protocols.authentication import Principal
from kora.protocols.boundary import BoundaryModel
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import MAX_COUNT, Count, GrantBinding, Identifier, Sha256
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import PROCESS_BYTES, ClaimSystem

PREPARED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.attempt_claim.prepared",
        COMPONENT,
        Level.DEBUG,
        "selected attempt claim decision prepared",
        {"outcome": FieldKind.STRING},
    )
)


class ClaimOutcome(StrEnum):
    INELIGIBLE = "ineligible"
    REDIRECT = "redirect"
    EXPIRE = "expire"
    DEADLINE_CROSSED = "deadline_crossed"
    MAINTAINED = "maintained"
    GRANTED = "granted"
    REPLAYED = "replayed"


@dataclass(frozen=True, slots=True, repr=False)
class ClaimDecision:
    outcome: ClaimOutcome
    delivery: ClaimDelivery | None = None
    redirect: str | None = None
    run_expiry: bool = False


class ClaimReceipt(BoundaryModel):
    id: Identifier
    attempt_id: Identifier
    execution_domain_id: Identifier
    lease_epoch: Count
    mode: Literal["execute", "recover"]
    claim_digest: Sha256
    prefix_count: Count
    prefix_digest: Sha256


async def claim_receipt(
    connection: AsyncConnection, query: ClaimQuery, maximum: int
) -> ClaimReceipt | None:
    receipt = await claim_record(
        connection,
        ClaimReceipt,
        attempt_dispatcher,
        and_(
            attempt_dispatcher.c.worker_id == query.worker_id,
            attempt_dispatcher.c.incarnation_id == query.incarnation_id,
            attempt_dispatcher.c.claim_id == query.claim_id,
        ),
        maximum,
    )
    if receipt is not None and receipt.claim_digest != query.digest():
        raise ClaimAccessRejected("conflict")
    return receipt


@dataclass(frozen=True, slots=True, repr=False)
class ClaimReplayAuthority:
    receipt: ClaimReceipt
    target: ClaimTarget
    incarnation: ClaimIncarnation
    lease_until: datetime


async def claim_replay_authority(
    connection: AsyncConnection,
    query: ClaimQuery,
    principal: Principal,
    worker_bytes: int,
    dispatcher_bytes: int,
    limits: ClaimSourceReadLimits,
    clock: Clock,
    *,
    team: TeamExecution | None = None,
) -> ClaimReplayAuthority:
    _, incarnation = await claim_worker(connection, query, principal, worker_bytes)
    receipt = await claim_receipt(connection, query, dispatcher_bytes)
    if receipt is None:
        raise ClaimAccessRejected("stale")
    target = await claim_target(connection, receipt.attempt_id, limits)
    if target is None:
        raise ClaimAccessRejected("stale")
    if not any(
        grant.namespace_id == target.run.namespace_id for grant in principal.namespaces
    ):
        raise ClaimAccessRejected("forbidden")
    if not await GraphAccounts().permits_claim(
        connection,
        target.run.namespace_id,
        target.run.graph_id,
        target.run.id,
        team=team is not None,
        recorded=team.recorded_claim if team else None,
        lock=False,
    ) or (
        team is not None
        and (
            not await team.available_for(
                connection, target.run.namespace_id, lock=False
            )
            or not team.matches(query)
        )
    ):
        raise ClaimAccessRejected("stale")
    saved = target.attempt
    until = saved.lease_until
    if (
        saved.worker_id != query.worker_id
        or saved.lease_owner != query.worker_id
        or saved.lease_epoch != receipt.lease_epoch
        or saved.execution_domain_id != receipt.execution_domain_id
        or receipt.execution_domain_id != query.execution_domain_id
        or until is None
        or until <= normalise_timestamp(clock.now())
    ):
        raise ClaimAccessRejected("stale")
    return ClaimReplayAuthority(receipt, target, incarnation, until)


async def claim_policy_current(
    connection: AsyncConnection, namespace_id: str, revision: int | None
) -> bool:
    fields = namespace.c
    statement = select(fields.policy_revision).where(fields.id == namespace_id)
    return revision is None or await connection.scalar(statement) == revision


def _delivery(
    target: ClaimTarget,
    prepared: SelectedClaim,
    grant: GrantBinding,
    history: GrantHistorySnapshot,
    mode: Literal["execute", "recover"],
    until: datetime,
    binding: RecordedDeadlineBinding,
) -> ClaimDelivery:
    saved = target.attempt
    if saved.acknowledged_segment_offset is None:
        raise ClaimSourcesRejected()
    system = ClaimSystem(
        attempt_id=saved.id,
        run_id=target.run.id,
        namespace_id=target.run.namespace_id,
        node_path=target.node.node_path,
        execution_domain_id=grant.execution_domain_id,
        dispatcher_id=grant.dispatcher_id,
        mode=mode,
        lease_epoch=grant.lease_epoch,
        lease_until=until,
        deadline=prepare_deadline_record(binding.deadline),
        process=grant.process,
        current_grant=grant,
        grant_history=history,
        execution_request=prepared.request,
        handle=prepared.handle,
        acknowledged_segment_offset=saved.acknowledged_segment_offset,
        permitted_actions=("seal_request",)
        if mode == "execute"
        and history.count == 1
        and (saved.runtime != "docker" or prepared.request is None)
        else ("observe", "retire"),
    )
    snapshot = prepared.snapshot
    if (
        snapshot.material.immutable.members | snapshot.policy.members
    ) & ClaimSystem.model_fields.keys():
        raise ClaimSourcesRejected()
    return ClaimDelivery(snapshot.material.immutable, snapshot.policy, system)


def deliver_claim_replay(
    query: ClaimQuery, authority: ClaimReplayAuthority, prepared: SelectedClaim
) -> ClaimDelivery:
    if not isinstance(prepared.deadline, RecordedDeadlineBinding):
        raise ClaimSourcesRejected()
    receipt, target = authority.receipt, authority.target
    grant = GrantBinding(
        dispatcher_id=receipt.id,
        worker_id=query.worker_id,
        incarnation_id=query.incarnation_id,
        lease_epoch=receipt.lease_epoch,
        execution_domain_id=receipt.execution_domain_id,
        process=authority.incarnation.process,
    )
    history = GrantHistorySnapshot(
        version=1,
        namespace_id=target.run.namespace_id,
        attempt_id=receipt.attempt_id,
        execution_domain_id=receipt.execution_domain_id,
        upper_epoch=receipt.lease_epoch,
        count=receipt.prefix_count,
        digest=receipt.prefix_digest,
    )
    delivery = _delivery(
        target,
        prepared,
        grant,
        history,
        receipt.mode,
        authority.lease_until,
        prepared.deadline,
    )
    _record_claim_decision(ClaimOutcome.REPLAYED)
    return delivery


async def _reconcile(
    context: ExpiryContext, target: ClaimTarget, maximum: int, now: datetime
) -> ClaimDecision:
    saved = target.attempt
    row = await claim_row(
        context.connection,
        attempt_dispatcher,
        and_(
            attempt_dispatcher.c.attempt_id == saved.id,
            attempt_dispatcher.c.lease_epoch == saved.lease_epoch,
        ),
        ("worker_id", "execution_domain_id", "closed_at"),
        maximum,
    )
    if row is None or (row["worker_id"], row["execution_domain_id"]) != (
        saved.worker_id,
        saved.execution_domain_id,
    ):
        raise ClaimSourcesRejected()
    await context.connection.execute(
        update(attempt)
        .where(attempt.c.id == saved.id)
        .values(
            current_dispatcher_open=row["closed_at"] is None,
            updated_at=now,
        )
    )
    return ClaimDecision(ClaimOutcome.MAINTAINED)


def _first_claim_sources(prepared: SelectedClaim) -> bool:
    return (
        prepared.handle is None
        and prepared.request is None
        and prepared.snapshot.sources.values["deadline_binding"] is None
        and prepared.snapshot.sources.values["execution_policy"] is None
    )


def _first(target: ClaimTarget, prepared: SelectedClaim) -> bool:
    saved = target.attempt
    return (
        saved.status == "created"
        and saved.execution_state == "not_started"
        and saved.lease_epoch == 0
        and saved.started_at is None
        and saved.execution_domain_id is None
        and saved.worker_id is None
        and saved.lease_owner is None
        and saved.lease_until is None
        and saved.deadline is None
        and saved.deadline_expired_at is None
        and not saved.recovery_required
        and _first_claim_sources(prepared)
    )


async def _grant_receipt(
    connection: AsyncConnection,
    saved: ClaimAttempt,
    epoch: int,
    dispatcher_bytes: int,
) -> ClaimReceipt | None:
    fields = attempt_dispatcher.c
    matches = and_(
        fields.attempt_id == saved.id,
        fields.lease_epoch == epoch,
        fields.execution_domain_id == saved.execution_domain_id,
        fields.claim_id.is_not(None),
    )
    if epoch == saved.lease_epoch:
        matches &= and_(
            fields.worker_id == saved.worker_id,
            fields.closed_at.is_(None)
            if saved.current_dispatcher_open
            else fields.closed_at.is_not(None),
        )
    return await claim_record(
        connection, ClaimReceipt, attempt_dispatcher, matches, dispatcher_bytes
    )


async def _first_selection_superseded(
    connection: AsyncConnection,
    saved: ClaimAttempt,
    prepared: SelectedClaim,
    revision: int,
    dispatcher_bytes: int,
) -> bool:
    if (
        prepared.history is not None
        or not _first_claim_sources(prepared)
        or saved.lease_epoch == 0
        or saved.started_at is None
        or saved.worker_id is None
        or saved.execution_domain_id is None
        or saved.current_dispatcher_open is None
    ):
        return False
    if saved.lease_until is None:
        if saved.lease_owner is not None or (
            saved.current_dispatcher_open and not saved.recovery_required
        ):
            return False
    elif saved.lease_owner != saved.worker_id or saved.lease_until <= saved.started_at:
        return False
    receipt = await _grant_receipt(connection, saved, 1, dispatcher_bytes)
    if (
        receipt is None
        or receipt.mode != "execute"
        or receipt.prefix_count != 1
        or (
            saved.lease_epoch > 1
            and await _grant_receipt(
                connection, saved, saved.lease_epoch, dispatcher_bytes
            )
            is None
        )
        or not await first_claim_basis_available(connection)
    ):
        return False
    basis = await read_first_claim_basis(connection, receipt.id)
    if basis is None or basis.source_revision != prepared.snapshot.sources.revision + 1:
        return False
    sealed = await connection.scalar(
        select(attempt.c.execution_request.is_not(None)).where(attempt.c.id == saved.id)
    )
    return revision == basis.source_revision + int(sealed is True)


async def _grant(
    context: ExpiryContext,
    query: ClaimQuery,
    principal: Principal,
    target: ClaimTarget,
    prepared: SelectedClaim,
    scope: HistoryScope,
    grant: GrantBinding,
    mode: Literal["execute", "recover"],
    binding: RecordedDeadlineBinding,
    first: bool,
    now: datetime,
    limits: ClaimSourceReadLimits,
    history_limits: HistoryReadLimits,
) -> ClaimDecision:
    connection, saved = context.connection, target.attempt
    until = now + timedelta(seconds=120)
    first_expires = (
        first and binding.deadline is not None and binding.deadline.at <= now
    )
    maximum = 2**31 - 1 if connection.dialect.name == POSTGRESQL else MAX_COUNT
    recovery_limit = maximum - int(first_expires)
    if saved.recovery_version >= recovery_limit:
        raise ClaimSourcesRejected()
    source_revision = None
    if first:
        values = {
            "deadline_binding": deadline_document(
                prepare_deadline_record(binding.deadline)
            )
        }
        allowance = dict(zip(SOURCE_FIELDS, limits.fields, strict=True))[
            "deadline_binding"
        ]
        sources = prepare_claim_sources(values, {"deadline_binding": allowance})
        source_revision = await update_claim_sources(
            connection,
            context.locks,
            target.binding(),
            sources,
            limits,
            prepared.snapshot.sources.revision,
            now,
        )
    else:
        await recover_expired_lease(context, saved.id)
    updated_attempt = await connection.scalar(
        update(attempt)
        .where(attempt.c.id == saved.id, attempt.c.recovery_version < recovery_limit)
        .values(
            worker_id=query.worker_id,
            lease_owner=query.worker_id,
            lease_epoch=grant.lease_epoch,
            recovery_version=attempt.c.recovery_version + 1,
            lease_until=until,
            execution_domain_id=query.execution_domain_id,
            execution_state="stopped"
            if saved.execution_state == "stopped"
            else "unknown",
            current_dispatcher_open=True,
            status="claimed" if first else saved.status,
            started_at=now if first else saved.started_at,
            deadline=None if binding.deadline is None else binding.deadline.at,
            updated_at=now,
        )
        .returning(attempt.c.id)
    )
    if updated_attempt is None:
        raise ClaimSourcesRejected()
    history = await append_grant(
        connection, context.locks, scope, grant, mode, now, history_limits
    )
    if history is None:
        raise ClaimSourcesRejected()
    delivery = _delivery(target, prepared, grant, history, mode, until, binding)
    await connection.execute(
        update(attempt_dispatcher)
        .where(attempt_dispatcher.c.id == grant.dispatcher_id)
        .values(
            claim_id=query.claim_id,
            claim_digest=query.digest(),
        )
    )
    if source_revision is not None:
        try:
            if await first_claim_basis_available(connection):
                if mode != "execute" or history.count != 1:
                    raise ClaimSourcesRejected()
                await insert_first_claim_basis(
                    connection,
                    grant.dispatcher_id,
                    source_revision,
                    prepared.snapshot.material.configured_stall_us,
                )
        except ClaimSourcesRejected:
            raise_safe(ClaimWriterFailed())
    if first:
        await connection.execute(
            insert(event).values(
                id=context.identifiers.new(),
                namespace_id=target.run.namespace_id,
                run_id=target.run.id,
                node_instance_id=target.node.id,
                attempt_id=saved.id,
                kind="attempt.claimed",
                actor={
                    "kind": "service",
                    "owner": principal.owner,
                    "token_id": principal.token_id,
                },
                payload={
                    "number": saved.number,
                    "worker_id": query.worker_id,
                    "error_class": None,
                },
                at=now,
                created_at=now,
                updated_at=now,
            )
        )
        if first_expires:
            await record_attempt_expiry(context, saved.id, now)
    return ClaimDecision(ClaimOutcome.GRANTED, delivery)


async def _claim(
    context: ExpiryContext,
    attempt_id: str,
    query: ClaimQuery,
    principal: Principal,
    prepared: SelectedClaim | None,
    limits: ClaimSourceReadLimits,
    history_limits: HistoryReadLimits,
    worker_bytes: int,
    uncertainty: timedelta,
    *,
    settle_deadline_refusal: bool,
    team: TeamExecution | None,
) -> ClaimDecision:
    connection = context.connection
    context.locks.require_connection(connection)
    context.locks.require(context.run_id)
    if (
        connection.dialect.name == POSTGRESQL
        and not await postgres_transaction_is_writable(connection)
    ):
        raise ClaimSourcesRejected()
    registered, incarnation = await claim_worker(
        connection, query, principal, worker_bytes, lock=True
    )
    receipt = await claim_receipt(connection, query, history_limits.dispatcher_row)
    if receipt is not None:
        return ClaimDecision(ClaimOutcome.REDIRECT, redirect=receipt.attempt_id)
    target = await claim_target(
        connection,
        attempt_id,
        limits,
        lock=True,
        run_id=context.run_id,
        skip_locked=True,
    )
    if target is None:
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    saved, node, parent = target.attempt, target.node, target.run
    if (parent.id, parent.namespace_id, parent.graph_id, parent.graph_version_id) != (
        context.run_id,
        context.scope.namespace_id,
        context.scope.graph_id,
        context.scope.version_id,
    ) or parent.namespace_id not in {
        entry.namespace_id for entry in principal.namespaces
    }:
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    if (
        (prepared is not None and prepared.snapshot.team is not team)
        or not await GraphAccounts().permits_claim(
            connection,
            parent.namespace_id,
            parent.graph_id,
            parent.id,
            team=team is not None,
            recorded=team.recorded_claim if team else None,
            lock=True,
        )
        or (
            team is not None
            and (
                not await team.available_for(connection, parent.namespace_id, lock=True)
                or not team.matches(query)
            )
        )
    ):
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    now = normalise_timestamp(context.clock())
    if (
        not settle_deadline_refusal
        and saved.worker_id == query.worker_id
        and saved.current_dispatcher_open is None
        and saved.lease_until is not None
        and saved.lease_until > now
    ):
        return await _reconcile(context, target, history_limits.dispatcher_row, now)
    if prepared is None:
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    if prepared.snapshot.sources.binding != target.binding():
        raise ClaimSourcesRejected()
    cleanup = (
        prepared.snapshot.has_subgraph
        and saved.desired_state == "cancel"
        and saved.lease_epoch > 0
    )
    if (
        target.body is not None and team is not None and not team.local_team
    ) or not await claim_inputs_current(
        connection, prepared.snapshot, cleanup=cleanup, number=saved.number
    ):
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    sources = prepared.snapshot.sources
    revision = await recheck_claim_source_revision(
        connection, context.locks, sources, limits
    )
    if revision is None or not await claim_policy_current(
        connection, parent.namespace_id, prepared.snapshot.policy_revision
    ):
        raise ClaimSourcesRejected()
    if revision != sources.revision:
        if not settle_deadline_refusal and await _first_selection_superseded(
            connection, saved, prepared, revision, history_limits.dispatcher_row
        ):
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
        raise ClaimSourcesRejected()
    if (
        saved.runtime != query.runtime
        or (saved.status not in ACTIVE_ATTEMPT_STATUSES and not saved.recovery_required)
        or (saved.lease_until is not None and saved.lease_until > now)
    ):
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    first = _first(target, prepared)
    current = node.current_attempt_id == saved.id and node.status in (
        "queued",
        "running",
    )
    eligible = (
        current
        and parent.status == "running"
        and saved.desired_state == "run"
        and saved.cancel_cause is None
        and all(
            value is None
            for value in (
                saved.deadline_expired_at,
                node.deadline_expired_at,
                parent.deadline_expired_at,
            )
        )
    )
    if settle_deadline_refusal and not first:
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    if (
        parent.status == "running"
        and parent.deadline_expired_at is None
        and parent.started_at is not None
        and isinstance(prepared.run_timeout, int)
        and (now - parent.started_at) // timedelta(microseconds=1)
        >= prepared.run_timeout
    ):
        if settle_deadline_refusal:
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
        await record_run_expiry(context, now)
        return ClaimDecision(ClaimOutcome.EXPIRE, run_expiry=True)
    subgraph = None
    if target.body is not None:
        owner = target.body
        fields = node_instance.c
        row = (
            await connection.execute(
                select(
                    fields.started_at, fields.status, fields.deadline_expired_at
                ).where(
                    fields.id == owner.wrapper_id,
                    fields.run_id == parent.id,
                    fields.subgraph_attempt == owner.number,
                    fields.node_path == owner.wrapper,
                    fields.kind == "subgraph",
                    fields.top_level.is_(True),
                )
            )
        ).one_or_none()
        if row is None or not isinstance(row.started_at, datetime):
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
        timeout = prepare_claim_timeout(prepared.snapshot.material.body_timeout)
        subgraph = (owner.wrapper_id, row.started_at, timeout)
        eligible = (
            eligible and row.status == "running" and row.deadline_expired_at is None
        )
        if (
            eligible
            and isinstance(timeout, int)
            and (now - row.started_at) // timedelta(microseconds=1) >= timeout
        ):
            await connection.execute(
                update(node_instance)
                .where(fields.id == owner.wrapper_id)
                .values(deadline_expired_at=now, updated_at=now)
            )
            await context.mark(now)
            return ClaimDecision(ClaimOutcome.EXPIRE)
    if first:
        if not eligible or node.status != "queued" or parent.started_at is None:
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
        exists = await connection.scalar(
            select(
                select(attempt_dispatcher.c.id)
                .where(attempt_dispatcher.c.attempt_id == saved.id)
                .exists()
            )
        )
        if exists:
            raise ClaimSourcesRejected()
        try:
            binding = RecordedDeadlineBinding(
                first_claim_deadline(
                    parent.id,
                    saved.id,
                    parent.started_at,
                    now,
                    prepared.run_timeout,
                    prepared.attempt_timeout,
                    uncertainty,
                    admitted_at=saved.created_at,
                    subgraph=subgraph,
                )
            )
        except ClaimDeadlineCrossed:
            if settle_deadline_refusal:
                if not await worker_slot_available(
                    connection, query.worker_id, registered.capacity, now
                ) or not await close_undispatched_attempt(
                    context, saved.id, refused_at=now, body=target.body
                ):
                    return ClaimDecision(ClaimOutcome.INELIGIBLE)
            return ClaimDecision(ClaimOutcome.DEADLINE_CROSSED)
        if settle_deadline_refusal:
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
    else:
        if (
            saved.execution_domain_id != query.execution_domain_id
            or saved.started_at is None
            or saved.lease_epoch == 0
        ):
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
        if not isinstance(prepared.deadline, RecordedDeadlineBinding):
            raise ClaimSourcesRejected()
        binding = prepared.deadline
        if binding.deadline is not None and binding.deadline.at <= now:
            if (
                saved.deadline_expired_at is None
                and not cleanup
                and parent.status == "running"
                and parent.deadline_expired_at is None
            ):
                scope = await observe_claim_attempt_expiry(context, saved.id, now)
                return ClaimDecision(ClaimOutcome.EXPIRE, run_expiry=scope == "run")
            eligible = False
        state = LeaseState.model_validate(
            {name: getattr(saved, name) for name in LeaseState.model_fields}
        )
        if not saved.recovery_required and await closed_reporting_lease(context, state):
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
    scope = HistoryScope(
        parent.namespace_id, parent.id, node.id, saved.id, query.execution_domain_id
    )
    if not first:
        if prepared.history is None or prepared.history.scope != scope:
            raise ClaimSourcesRejected()
        if prepared.history.grants:
            await save_history_batch(
                connection, context.locks, prepared.history, history_limits
            )
            return ClaimDecision(ClaimOutcome.MAINTAINED)
        latest = await read_history_rows(
            connection, scope, history_limits, PROCESS_BYTES, maximum=1, newest=True
        )
        if not latest or latest[0].prefix is None:
            raise ClaimSourcesRejected()
    if not await worker_slot_available(
        connection, query.worker_id, registered.capacity, now
    ):
        return ClaimDecision(ClaimOutcome.INELIGIBLE)
    grant = GrantBinding(
        dispatcher_id=context.identifiers.new(),
        worker_id=query.worker_id,
        incarnation_id=query.incarnation_id,
        lease_epoch=saved.lease_epoch + 1,
        execution_domain_id=query.execution_domain_id,
        process=incarnation.process,
    )
    mode = (
        "execute"
        if eligible
        and saved.status != "finishing"
        and (not prepared.snapshot.has_subgraph or first)
        and (first or team is None or team.runtime != "docker")
        else "recover"
    )
    return await _grant(
        context,
        query,
        principal,
        target,
        prepared,
        scope,
        grant,
        mode,
        binding,
        first,
        now,
        limits,
        history_limits,
    )


async def claim_attempt(
    context: ExpiryContext,
    attempt_id: str,
    query: ClaimQuery,
    principal: Principal,
    prepared: SelectedClaim | None,
    limits: ClaimSourceReadLimits,
    history_limits: HistoryReadLimits,
    worker_bytes: int,
    uncertainty: timedelta,
    *,
    settle_deadline_refusal: bool = False,
    team: TeamExecution | None = None,
) -> ClaimDecision:
    try:
        result = await _claim(
            context,
            attempt_id,
            query,
            principal,
            prepared,
            limits,
            history_limits,
            worker_bytes,
            uncertainty,
            settle_deadline_refusal=settle_deadline_refusal,
            team=team,
        )
        if result.outcome is ClaimOutcome.GRANTED and team is not None:
            team.require_match(query)
            writer_transaction(context.connection).before_commit(
                partial(team.require_match, query)
            )
    except asyncio.CancelledError as error:
        clear_exception_details(error)
        raise
    except DeadlineRecordRejected:
        raise_safe(ClaimSourcesRejected())
    except (ClaimAccessRejected, ClaimSourcesRejected, GrantHistoryRejected):
        raise
    except (
        SQLAlchemyError,
        OSError,
        ValueError,
        TypeError,
        OverflowError,
        ExpiryFailed,
    ):
        raise_safe(ClaimWriterFailed())
    finally:
        del context, query, principal, prepared
    _record_claim_decision(result.outcome)
    return result


def _record_claim_decision(outcome: ClaimOutcome) -> None:
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(PREPARED, outcome=outcome.value)
