import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import cast

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from kora.db.admission_snapshot_reads import InitialAdmissionStatus
from kora.db.admission_waits import due_admission_wait, open_wait_matches
from kora.db.attempt_capacity import RunRecovery
from kora.db.claim_source_values import PreparedClaimSources, prepare_claim_sources
from kora.db.claim_sources import (
    ClaimSourceBinding,
    ClaimSourceReadLimits,
    verify_claim_source_binding,
)
from kora.db.claim_sources_v1 import SOURCE_FIELDS
from kora.db.dependency_reads import current_body
from kora.db.native_values import native_value_bound
from kora.db.tables import attempt, namespace, node_instance, price_table, wait
from kora.db.transactions import raise_private_metadata_error
from kora.db.types import POSTGRESQL, normalise_timestamp
from kora.engine.admission_wait import (
    AdmissionWaitFailed,
    AdmissionWaitState,
    save_admission_wait,
)
from kora.engine.attempt_capacity import (
    AttemptCapSourceChanged,
    CapacityLimit,
    PreparedGraphCaps,
    check_attempt_capacity,
)
from kora.engine.attempt_publication import BranchGate, PublishedInput, inputs_current
from kora.engine.claim_sources import DecodedClaimSources, insert_claim_attempt
from kora.engine.claim_timing import ClaimTimeout
from kora.engine.dependency_rules import DependencyOutcome
from kora.engine.dependency_settlement import read_dependencies
from kora.engine.expiry import observe_run_expiry
from kora.engine.expiry_context import ExpiryContext, ExpiryFailed, ExpiryState
from kora.engine.expiry_reads import timeout_reached
from kora.engine.fan_out import claim_item
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT
from kora.engine.personal_signals import wait_for_signal
from kora.engine.readiness import ReadinessNode
from kora.engine.run_promotion_read import read_promotion_status
from kora.engine.writer_mode import writable_postgres_transaction
from kora.ir.personal_extensions import Signal
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import clear_exception_details

PREPARED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.attempt_admission.prepared",
        COMPONENT,
        Level.DEBUG,
        "attempt admission prepared for commit",
        {"outcome": FieldKind.STRING},
    )
)


@dataclass(frozen=True, slots=True, repr=False)
class PreparedAttemptAdmission:
    binding: ClaimSourceBinding
    pin: GraphVersionPin
    node: ReadinessNode
    runtime: str
    namespace_revision: int
    sources: PreparedClaimSources
    predecessors: tuple[ReadinessNode, ...]
    absent_producers: tuple[str, ...]
    run_timeout: ClaimTimeout
    attempt_timeout: ClaimTimeout
    published_inputs: tuple[PublishedInput, ...] = ()
    gates: tuple[BranchGate, ...] = ()
    body_timeout: str | None = None
    draft: bool = False
    signal: Signal | None = None


@dataclass(frozen=True, slots=True, repr=False)
class _ReservedAttempt:
    prepared: PreparedAttemptAdmission
    created_at: datetime
    wait_id: str | None
    announce_ready: bool


class AttemptAdmissionState(StrEnum):
    QUEUED = "queued"
    WAITING = "waiting"
    EXPIRED = "expired"
    REFUSED = "refused"


class AttemptAdmissionFailed(RuntimeError):
    def __init__(self) -> None:
        super().__init__("attempt admission failed")


class AttemptAdmissionStale(AttemptAdmissionFailed):
    pass


def _latest_price(namespace_id: str | None, at: datetime) -> ColumnElement[str]:
    return (
        select(price_table.c.id)
        .where(
            price_table.c.namespace_id == namespace_id,
            text("price_table.version = 1"),
            price_table.c.effective_from <= at,
        )
        .order_by(price_table.c.effective_from.desc())
        .limit(1)
        .scalar_subquery()
    )


def _initial_values(
    binding: ClaimSourceBinding, runtime: str, now: datetime, number: int = 1
) -> dict[str, object]:
    return {
        "id": binding.attempt_id,
        "node_instance_id": binding.node_id,
        "number": number,
        "runtime": runtime,
        "execution_state": "not_started",
        "recovery_version": 0,
        "recovery_required": False,
        "status": "created",
        "desired_state": "run",
        "record_version": 1,
        "infrastructure_retries": 0,
        "lease_epoch": 0,
        "counters": {},
        "scratch": {},
        "price_table_id": binding.price_table_id,
        "created_at": now,
        "updated_at": now,
    }


async def queue_personal_retry(
    context: ExpiryContext,
    sources: DecodedClaimSources,
    limits: ClaimSourceReadLimits,
    number: int,
    runtime: str,
    now: datetime,
) -> str:
    context.require_capacity(runtime)
    previous = sources.binding
    price = await context.connection.scalar(
        select(
            func.coalesce(
                _latest_price(context.scope.namespace_id, now), _latest_price(None, now)
            )
        )
    )
    if not price or not await context.connection.scalar(
        select(node_instance.c.id).where(
            node_instance.c.id == previous.node_id,
            node_instance.c.run_id == context.run_id,
            node_instance.c.status == "failed",
            node_instance.c.current_attempt_id == previous.attempt_id,
            node_instance.c.attempt_count == number - 1,
            current_body(context.run_id, previous.body),
            node_instance.c.deadline_expired_at.is_(None),
        )
    ):
        raise ValueError("retry source is unavailable")
    binding = replace(
        previous, attempt_id=context.identifiers.new(), price_table_id=price
    )
    prepared = prepare_claim_sources(
        {
            name: sources.values[name] if name == "input_bindings" else None
            for name in SOURCE_FIELDS
        },
        dict(zip(SOURCE_FIELDS, limits.fields, strict=True)),
    )
    values = _initial_values(binding, runtime, now, number)
    if native_value_bound(values) + 128 * len(attempt.c) + sum(
        field.native_bytes for field in prepared.fields
    ) > min(limits.attempt_row, context.attempt_bytes):
        raise ValueError("retry attempt exceeds the row allowance")
    await insert_claim_attempt(
        context.connection, context.locks, binding, values, prepared, limits, now
    )
    await context.connection.execute(
        update(node_instance)
        .where(node_instance.c.id == binding.node_id)
        .values(
            status="queued",
            attempt_count=number,
            current_attempt_id=binding.attempt_id,
            updated_at=now,
        )
    )
    if not await verify_claim_source_binding(context.connection, binding, limits):
        raise ValueError("retry attempt exceeds its final row allowance")
    await context.event(
        "node.queued",
        {"node_path": binding.node_path, "reason": "retry"},
        now,
        binding.node_id,
        binding.attempt_id,
    )
    await context.mark(now)
    return binding.attempt_id


async def _eligible(
    context: ExpiryContext,
    prepared: PreparedAttemptAdmission,
    limits: ClaimSourceReadLimits,
    expected_wait_id: str | None,
    periodic_recheck: bool,
) -> InitialAdmissionStatus | None:
    connection, binding = context.connection, prepared.binding
    parent = binding.run
    context.locks.require_connection(connection)
    context.require_capacity(prepared.runtime)
    if (
        (parent.namespace_id, parent.graph_id, parent.version_id, parent.run_id)
        != (
            context.scope.namespace_id,
            context.scope.graph_id,
            context.scope.version_id,
            context.run_id,
        )
        or prepared.node.instance_path != binding.node_path
        or prepared.node.body != binding.body
        or prepared.node.kind not in ("agent", "command")
        or (
            connection.dialect.name == POSTGRESQL
            and not await writable_postgres_transaction(connection)
        )
        or not await verify_claim_source_binding(
            connection, binding, limits, include_attempt=False
        )
        or await read_promotion_status(
            connection, context.scope, prepared.pin, context.run_id, context.limits
        )
        != "running"
        or await connection.scalar(
            select(namespace.c.policy_revision).where(
                namespace.c.id == parent.namespace_id
            )
        )
        != prepared.namespace_revision
    ):
        return None
    states: tuple[InitialAdmissionStatus, ...] = (
        ("pending", "ready") if expected_wait_id is None else ("waiting",)
    )
    state: object = await connection.scalar(
        select(node_instance.c.status).where(
            node_instance.c.id == binding.node_id,
            node_instance.c.status.in_(states),
            node_instance.c.kind == prepared.node.kind,
            node_instance.c.trigger_rule == prepared.node.trigger_rule,
            current_body(context.run_id, binding.body),
            node_instance.c.top_level.is_(binding.body is None),
            node_instance.c.subgraph_attempt
            == (1 if binding.body is None else binding.body.number),
            node_instance.c.attempt_count == 0,
            node_instance.c.current_attempt_id.is_(None),
            node_instance.c.started_at.is_(None),
            node_instance.c.deadline_expired_at.is_(None),
            node_instance.c.consumed_versions == {},
        )
    )
    if not isinstance(state, str) or state not in states:
        return None
    if periodic_recheck and expected_wait_id is not None:
        due = await due_admission_wait(
            connection, binding.node_id, normalise_timestamp(context.clock())
        )
        if due != expected_wait_id:
            return None
    elif not await open_wait_matches(connection, binding.node_id, expected_wait_id):
        return None
    if not await _dependencies_match(context, prepared):
        return None
    return cast(InitialAdmissionStatus, state)


async def _dependencies_match(
    context: ExpiryContext, prepared: PreparedAttemptAdmission
) -> bool:
    decision = await read_dependencies(
        context.connection,
        context.run_id,
        prepared.node,
        prepared.predecessors,
        absent_producers=prepared.absent_producers,
    )
    return decision.outcome is DependencyOutcome.SATISFIED and await inputs_current(
        context.connection,
        context.run_id,
        prepared.published_inputs,
        prepared.gates,
        prepared.binding.body,
        draft_contract=prepared.pin.execution_contract_digest
        if prepared.draft
        else None,
    )


async def _check_deadlines_and_signal(
    context: ExpiryContext,
    prepared: PreparedAttemptAdmission,
    expected_wait_id: str | None,
    now: datetime,
) -> AttemptAdmissionState | None:
    expiry = await observe_run_expiry(context, observed_at=now)
    if expiry is not ExpiryState.ACTIVE:
        return AttemptAdmissionState(expiry.value)
    binding, connection = prepared.binding, context.connection
    if prepared.signal is not None and await wait_for_signal(
        context,
        binding.node_id,
        binding.node_path,
        prepared.signal,
        expected_wait_id,
        now,
    ):
        return AttemptAdmissionState.WAITING
    if binding.body is not None:
        started = await connection.scalar(
            select(node_instance.c.started_at).where(
                node_instance.c.id == binding.body.wrapper_id
            )
        )
        if not isinstance(started, datetime):
            return AttemptAdmissionState.REFUSED
        if timeout_reached(started, now, prepared.body_timeout):
            await connection.execute(
                update(node_instance)
                .where(node_instance.c.id == binding.body.wrapper_id)
                .values(deadline_expired_at=now, updated_at=now)
            )
            await context.mark(now)
            return AttemptAdmissionState.EXPIRED
    return None


async def _wait_for_capacity(
    context: ExpiryContext,
    prepared: PreparedAttemptAdmission,
    limits: ClaimSourceReadLimits,
    observation: CapacityLimit | RunRecovery,
    *,
    pending: bool,
    interval: timedelta,
    expected_wait_id: str | None,
    preserve_wait: bool,
) -> AttemptAdmissionState:
    binding, connection = prepared.binding, context.connection
    now = normalise_timestamp(context.clock())
    expiry = await observe_run_expiry(context, observed_at=now)
    if expiry is not ExpiryState.ACTIVE:
        return AttemptAdmissionState(expiry.value)
    if pending:
        await connection.execute(
            update(node_instance)
            .where(node_instance.c.id == binding.node_id)
            .values(status="ready", updated_at=now)
        )
        await context.event(
            "node.ready",
            {"node_path": binding.node_path, "reason": None},
            now,
            binding.node_id,
        )
    waiting = await save_admission_wait(
        context,
        binding,
        limits,
        prepared.runtime,
        observation,
        interval=interval,
        expected_wait_id=expected_wait_id,
        observed_at=now,
        preserve_wait=preserve_wait,
    )
    if waiting is AdmissionWaitState.REFUSED:
        raise AdmissionWaitFailed()
    return (
        AttemptAdmissionState.EXPIRED
        if waiting is AdmissionWaitState.EXPIRED
        else AttemptAdmissionState.WAITING
    )


async def _reserve(
    context: ExpiryContext,
    prepared: PreparedAttemptAdmission,
    limits: ClaimSourceReadLimits,
    caps: PreparedGraphCaps,
    *,
    state: InitialAdmissionStatus,
    global_limit: int | None,
    runtime_limit: int | None,
    interval: timedelta,
    expected_wait_id: str | None,
    preserve_wait: bool,
) -> _ReservedAttempt | AttemptAdmissionState:
    observation = await check_attempt_capacity(
        context,
        prepared.runtime,
        caps,
        global_limit=global_limit,
        runtime_limit=runtime_limit,
    )
    now = normalise_timestamp(context.clock())
    blocked = await _check_deadlines_and_signal(
        context, prepared, expected_wait_id, now
    )
    if blocked is not None:
        return blocked
    if observation is not None:
        return await _wait_for_capacity(
            context,
            prepared,
            limits,
            observation,
            pending=state == "pending",
            interval=interval,
            expected_wait_id=expected_wait_id,
            preserve_wait=preserve_wait,
        )
    binding, connection = prepared.binding, context.connection
    price = await connection.scalar(
        select(
            func.coalesce(
                _latest_price(context.scope.namespace_id, now), _latest_price(None, now)
            )
        )
    )
    values = _initial_values(binding, prepared.runtime, now)
    record_bytes = (
        native_value_bound(values)
        + 128 * len(attempt.c)
        + sum(field.native_bytes for field in prepared.sources.fields)
    )
    if price != binding.price_table_id or record_bytes > min(
        limits.attempt_row, context.attempt_bytes
    ):
        return AttemptAdmissionState.REFUSED
    await insert_claim_attempt(
        connection, context.locks, binding, values, prepared.sources, limits, now
    )
    if prepared.node.mapped is not None:
        await claim_item(connection, context.run_id, binding.node_path, now)
    return _ReservedAttempt(
        prepared, now, expected_wait_id, announce_ready=state != "ready"
    )


async def _queue(
    context: ExpiryContext, reserved: _ReservedAttempt, limits: ClaimSourceReadLimits
) -> AttemptAdmissionState:
    prepared, now = reserved.prepared, reserved.created_at
    binding, connection = prepared.binding, context.connection
    if reserved.wait_id is not None:
        await connection.execute(
            update(wait)
            .where(wait.c.id == reserved.wait_id)
            .values(status="satisfied", updated_at=now)
        )
    if reserved.announce_ready:
        await context.event(
            "node.ready",
            {"node_path": binding.node_path, "reason": None},
            now,
            binding.node_id,
        )
    await connection.execute(
        update(node_instance)
        .where(node_instance.c.id == binding.node_id)
        .values(
            status="queued",
            consumed_versions={
                entry.name: value.version_id
                for entry in prepared.node.inputs
                for value in prepared.published_inputs
                if entry.producer == value.producer and entry.output == value.output
            }
            if binding.body or prepared.draft
            else {},
            current_attempt_id=binding.attempt_id,
            attempt_count=1,
            updated_at=now,
        )
    )
    await context.event(
        "node.queued",
        {"node_path": binding.node_path, "reason": None},
        now,
        binding.node_id,
        binding.attempt_id,
    )
    await context.mark(now)
    if not await verify_claim_source_binding(connection, binding, limits):
        raise ValueError("the admitted attempt exceeds its final row allowance")
    return AttemptAdmissionState.QUEUED


async def admit_attempt(
    context: ExpiryContext,
    prepared: PreparedAttemptAdmission,
    limits: ClaimSourceReadLimits,
    caps: PreparedGraphCaps,
    *,
    global_limit: int | None,
    runtime_limit: int | None,
    interval: timedelta,
    expected_wait_id: str | None = None,
    periodic_recheck: bool = False,
    preserve_wait: bool = False,
) -> AttemptAdmissionState:
    result: _ReservedAttempt | AttemptAdmissionState = AttemptAdmissionState.REFUSED
    try:
        state = await _eligible(
            context, prepared, limits, expected_wait_id, periodic_recheck
        )
        if state is not None and interval > timedelta(0):
            result = await _reserve(
                context,
                prepared,
                limits,
                caps,
                state=state,
                global_limit=global_limit,
                runtime_limit=runtime_limit,
                interval=interval,
                expected_wait_id=expected_wait_id,
                preserve_wait=periodic_recheck and preserve_wait,
            )
        if isinstance(result, _ReservedAttempt):
            result = await _queue(context, result, limits)
    except asyncio.CancelledError as error:
        clear_exception_details(error)
        raise
    except AttemptCapSourceChanged:
        del context, prepared, limits, caps, result
        raise_private_metadata_error(AttemptAdmissionStale())
    except (
        SQLAlchemyError,
        ValueError,
        TypeError,
        RecursionError,
        OverflowError,
        ExpiryFailed,
        AdmissionWaitFailed,
    ):
        del context, prepared, limits, caps, result
        raise_private_metadata_error(AttemptAdmissionFailed())
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(PREPARED, outcome=result.value)
    return result
