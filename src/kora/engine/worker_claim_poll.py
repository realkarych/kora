import asyncio
import math
from collections import OrderedDict
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated

from pydantic import Field, StrictInt
from sqlalchemy import and_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from kora.db.claim_source_values import ClaimSourcesRejected, ClaimWriterFailed
from kora.db.connection import (
    WRITER_ENTRY_NATIVE_ERRORS,
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
    complete,
)
from kora.db.deadline_discovery import RunningRunSweep
from kora.db.first_claim_basis import (
    FirstClaimBasis,
    first_claim_basis_available,
    read_first_claim_basis,
    require_sqlite_claim_catalog,
)
from kora.db.first_claim_basis_v1 import FIRST_CLAIM_BASIS_SQLITE_BYTES
from kora.db.grant_history import (
    GrantHistoryRejected,
    HistoryReadLimits,
    HistoryScope,
    HistoryWriterFailed,
)
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import run, worker
from kora.db.types import POSTGRESQL, normalise_timestamp
from kora.db.worker_claim_poll import (
    MAX_CANDIDATES,
    advance_claim_cursor,
    claim_sweep_ceiling,
    claim_sweep_page,
)
from kora.db.worker_claims import unknown_worker_slot
from kora.engine.attempt_claims import (
    ClaimDecision,
    ClaimOutcome,
    ClaimReplayAuthority,
    claim_attempt,
    claim_policy_current,
    claim_receipt,
    claim_replay_authority,
    deliver_claim_replay,
)
from kora.engine.claim_context import (
    ClaimAccessRejected,
    ClaimQuery,
    ClaimRun,
    ClaimTarget,
    claim_record,
    claim_target,
    claim_worker,
)
from kora.engine.claim_material import ClaimRuntimeSelection, SelectedClaimNode
from kora.engine.claim_selection import (
    ClaimDelivery,
    SelectedClaim,
    prepare_selected_claim,
)
from kora.engine.claim_snapshot import (
    AcquiredClaimSnapshot,
    ClaimSnapshotLimits,
    PreparedClaimSnapshot,
    RetryHistoryUnavailable,
    UnsupportedTeamPolicy,
    acquire_claim_snapshot,
    acquire_claim_snapshot_sources,
    claim_inputs_current,
    observe_claim_snapshot,
    prepare_claim_snapshot,
)
from kora.engine.claim_sources import claim_sources_current
from kora.engine.expiry import finish_run_expiry
from kora.engine.expiry_context import (
    ACTIVE_ATTEMPT_STATUSES,
    ExpiryContext,
    ExpiryFailed,
)
from kora.engine.grant_history import acquire_history, prepare_history
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT, LockError, TransitionLocks
from kora.engine.personal_recovery import (
    ObserveExit,
    close_interrupted_attempt,
    interrupted_attempt,
    observe_interruption,
)
from kora.engine.run_promotion_read import PromotionReadLimits
from kora.engine.team_execution import TeamExecution
from kora.engine.writer_mode import writable_postgres_transaction
from kora.observability import CATALOG, EventSpec, Level, ProcessDiagnostics
from kora.observability.errors import clear_exception_details, raise_safe
from kora.protocols.authentication import Principal
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Identifier
from kora.protocols.runtime import RuntimeCapabilities
from kora.protocols.time import Clock


@dataclass(slots=True)
class ClaimReceiptLookupTiming:
    entered_at: float | None = None
    settled: tuple[float, bool] | None = None


_CLAIM_RECEIPT_LOOKUP: ContextVar[ClaimReceiptLookupTiming | None] = ContextVar(
    "claim_receipt_lookup", default=None
)
_MAX_CACHED_SWEEPS = 1024


@contextmanager
def observe_claim_receipt_lookup() -> Generator[ClaimReceiptLookupTiming]:
    timing = ClaimReceiptLookupTiming()
    token = _CLAIM_RECEIPT_LOOKUP.set(timing)
    try:
        yield timing
    finally:
        _CLAIM_RECEIPT_LOOKUP.reset(token)


RECOVERY_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.claim_expiry_recovery.finished",
        COMPONENT,
        Level.DEBUG,
        "startup Claim expiry recovery finished",
        {},
    )
)
RECOVERY_REFUSED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.claim_expiry_recovery.refused",
        COMPONENT,
        Level.ERROR,
        "startup Claim expiry recovery was refused",
        {},
    )
)
RUNNING_EXPIRY_LATCH: ColumnElement[bool] = and_(
    run.c.status == "running", run.c.deadline_expired_at.is_not(None)
)


class ClaimCursor(BoundaryModel):
    claim_cursor: Identifier | None
    claim_cursor_generation: Annotated[StrictInt, Field(ge=0, lt=2**63 - 1)]


@dataclass(slots=True, repr=False)
class ClaimScan:
    cursor: ClaimCursor
    candidates: tuple[str, ...]
    ceiling: str | None
    legacy: bool = False
    extended: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class ClaimSweep:
    generation: int
    position: str
    ceiling: str
    extended: bool

    def resume(self, cursor: ClaimCursor) -> tuple[str | None, bool]:
        generation = cursor.claim_cursor_generation
        position = cursor.claim_cursor
        if generation == self.generation and position == self.position:
            return self.ceiling, self.extended
        if (
            generation <= self.generation
            or position is None
            or position <= self.position
        ):
            return None, False
        if position <= self.ceiling:
            return self.ceiling, self.extended
        if self.extended:
            return position, False
        return None, True


class ClaimCursorChanged(ValueError):
    pass


class ClaimOverloaded(RuntimeError):
    pass


@dataclass(frozen=True)
class ClaimPollLimits:
    snapshot: ClaimSnapshotLimits
    history: HistoryReadLimits
    expiry: PromotionReadLimits
    worker_bytes: int
    read_seconds: float

    def __post_init__(self) -> None:
        self.snapshot.admit()
        if self.worker_bytes <= 0 or not 0 < self.read_seconds < math.inf:
            raise ValueError("worker Claim read admission must be finite and positive")

    @property
    def replay_bytes(self) -> int:
        sources = self.snapshot.sources
        basis = 96 * FIRST_CLAIM_BASIS_SQLITE_BYTES + 4096
        authority = (
            2 * self.worker_bytes
            + self.history.dispatcher_row
            + sources.run_row
            + sources.node_row
            + sources.attempt_row
        )
        return 2 * (basis + authority)


class WorkerClaimPoll:
    def __init__(
        self,
        database: Database,
        runtimes: Mapping[str, RuntimeCapabilities],
        clock: Clock,
        limits: ClaimPollLimits,
        uncertainty: timedelta,
        *,
        identifiers: IdentifierGenerator,
        team: TeamExecution | None = None,
        subgraphs: bool = False,
        personal_exit: ObserveExit | None = None,
    ) -> None:
        if uncertainty < timedelta(0):
            raise ValueError("worker Claim clock uncertainty cannot be negative")
        self.database = database
        self.runtimes = dict(runtimes)
        self.clock = clock
        self.limits = limits
        self.uncertainty = uncertainty
        self.team = team
        self.personal_exit = personal_exit if team is None else None
        self.subgraphs = subgraphs and (team is None or team.local_team)
        self.identifiers = identifiers
        self._sweeps: OrderedDict[tuple[str, str], ClaimSweep] = OrderedDict()

    async def _guard(
        self, connection: AsyncConnection, query: ClaimQuery, principal: Principal
    ) -> None:
        await connection.execute(select(1))
        if (
            connection.dialect.name == POSTGRESQL
            and not await writable_postgres_transaction(connection)
        ):
            raise ClaimSourcesRejected()
        await claim_worker(
            connection, query, principal, self.limits.worker_bytes, lock=True
        )

    async def _cursor(
        self, connection: AsyncConnection, query: ClaimQuery
    ) -> ClaimCursor:
        cursor = await claim_record(
            connection,
            ClaimCursor,
            worker,
            worker.c.id == query.worker_id,
            self.limits.worker_bytes,
        )
        if cursor is None:
            raise ClaimAccessRejected("forbidden")
        return cursor

    async def _seen(self, connection: AsyncConnection, query: ClaimQuery) -> None:
        now = normalise_timestamp(self.clock.now())
        await connection.execute(
            update(worker)
            .where(
                worker.c.id == query.worker_id,
                worker.c.last_seen_at <= now - timedelta(seconds=15),
            )
            .values(last_seen_at=now, updated_at=now)
        )

    async def _advance(
        self,
        connection: AsyncConnection,
        query: ClaimQuery,
        scan: ClaimScan,
        position: str | None,
    ) -> None:
        cursor = scan.cursor
        if not await advance_claim_cursor(
            connection,
            query.worker_id,
            cursor.claim_cursor,
            cursor.claim_cursor_generation,
            position,
            self.clock.now(),
        ):
            raise ClaimCursorChanged()
        if scan.ceiling is None and len(scan.candidates) == MAX_CANDIDATES:
            scan.ceiling = await claim_sweep_ceiling(
                connection, query.runtime, scan.candidates[-1]
            )

    def _runtime(
        self, selected: SelectedClaimNode, expected: str
    ) -> ClaimRuntimeSelection:
        runtime, vcs = selected.context["runtime"], selected.context["vcs"]
        if (
            runtime != expected
            or not isinstance(runtime, str)
            or not isinstance(vcs, str)
        ):
            raise ClaimSourcesRejected()
        capabilities = self.runtimes.get(runtime)
        if capabilities is None:
            raise ClaimSourcesRejected()
        return ClaimRuntimeSelection(runtime, vcs, capabilities.default_stall_after)

    async def _prepare(self, target: ClaimTarget) -> SelectedClaim:
        deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
        acquired = await acquire_claim_snapshot(
            self.database,
            target.binding(),
            self.limits.snapshot,
            deadline=deadline,
        )
        snapshot = self._prepare_snapshot(target, acquired)
        del acquired
        domain = target.attempt.execution_domain_id
        history = (
            None
            if domain is None
            else prepare_history(
                await acquire_history(
                    self.database,
                    HistoryScope(
                        target.run.namespace_id,
                        target.run.id,
                        target.node.id,
                        target.attempt.id,
                        domain,
                    ),
                    self.limits.history,
                    deadline=deadline,
                )
            )
        )
        return prepare_selected_claim(snapshot, history, target.attempt.deadline)

    def _prepare_snapshot(
        self,
        target: ClaimTarget,
        acquired: AcquiredClaimSnapshot,
        basis: FirstClaimBasis | None = None,
    ) -> PreparedClaimSnapshot:
        pin = GraphVersionPin(
            target.run.graph_id,
            target.run.graph_version_id,
            acquired.graph.digests[1].decode(acquired.graph.encoding),
        )
        return prepare_claim_snapshot(
            acquired,
            pin,
            lambda selected: self._runtime(selected, target.attempt.runtime),
            self.limits.snapshot,
            basis,
            team=self.team,
        )

    def _context(
        self, connection: AsyncConnection, locks: TransitionLocks, parent: ClaimRun
    ) -> ExpiryContext:
        return ExpiryContext(
            connection,
            locks,
            GraphResourceScope(
                parent.namespace_id,
                parent.graph_id,
                parent.graph_version_id,
            ),
            parent.id,
            self.clock.now,
            self.identifiers,
            self.limits.expiry,
            self.limits.snapshot.sources.attempt_row,
        )

    async def _finish_expiry(self, parent: ClaimRun) -> None:
        async with self.database.transaction() as writer:
            await require_sqlite_claim_catalog(writer)
            locks = TransitionLocks(writer)
            await locks.acquire_run(parent.id)
            await finish_run_expiry(self._context(writer, locks, parent))

    async def _recover_run_expiry(self, run_id: str) -> None:
        async with self.database.transaction() as writer:
            await require_sqlite_claim_catalog(writer)
            locks = TransitionLocks(writer)
            await locks.acquire_run(run_id)
            parent = await claim_record(
                writer,
                ClaimRun,
                run,
                and_(run.c.id == run_id, RUNNING_EXPIRY_LATCH),
                self.limits.expiry.parent_bytes,
            )
            if parent is not None:
                await finish_run_expiry(self._context(writer, locks, parent))

    async def _recover_run_expiries(self) -> None:
        sweep = RunningRunSweep()
        loop = asyncio.get_running_loop()
        while True:
            deadline = loop.time() + self.limits.read_seconds
            async with self.database.read_snapshot(deadline=deadline) as reader:
                await require_sqlite_claim_catalog(reader)
                page = await sweep.next_page(reader)
                if not page.run_ids:
                    return
                with await reader.execute(
                    select(run.c.id)
                    .where(run.c.id.in_(page.run_ids), RUNNING_EXPIRY_LATCH)
                    .order_by(run.c.id)
                ) as result:
                    pending = tuple(str(run_id) for run_id in result.scalars())
            for run_id in pending:
                await self._recover_run_expiry(run_id)
            if page.ceiling is None:
                return

    async def recover_expiry(self, diagnostics: ProcessDiagnostics) -> None:
        logger = diagnostics.logger(COMPONENT)
        try:
            await self._recover_run_expiries()
        except asyncio.CancelledError as error:
            clear_exception_details(error)
            raise
        except (
            *WRITER_ENTRY_NATIVE_ERRORS,
            DatabaseSnapshotRejected,
            ExpiryFailed,
            LockError,
            ValueError,
            TypeError,
            OverflowError,
        ):
            logger.emit(RECOVERY_REFUSED)
            raise_safe(ExpiryFailed())
        logger.emit(RECOVERY_FINISHED)

    async def _settle_deadline_refusal(
        self,
        target: ClaimTarget,
        query: ClaimQuery,
        principal: Principal,
        prepared: SelectedClaim | None,
    ) -> ClaimDecision:
        deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
        try:
            async with (
                asyncio.timeout_at(deadline),
                self.database.transaction(admission_deadline=deadline) as writer,
            ):
                await require_sqlite_claim_catalog(writer)
                locks = TransitionLocks(writer)
                if not await locks.acquire_run(target.run.id, wait=False):
                    raise ClaimWriterFailed()
                context = self._context(writer, locks, target.run)
                await locks.acquire_scopes(
                    context.capacity_scopes(target.attempt.runtime), deadline=deadline
                )
                decision = await claim_attempt(
                    context,
                    target.attempt.id,
                    query,
                    principal,
                    prepared,
                    self.limits.snapshot.sources,
                    self.limits.history,
                    self.limits.worker_bytes,
                    self.uncertainty,
                    team=self.team,
                    settle_deadline_refusal=True,
                )
                if decision.outcome is not ClaimOutcome.DEADLINE_CROSSED:
                    await complete(writer.rollback())
        except (
            *WRITER_ENTRY_NATIVE_ERRORS,
            ClaimSourcesRejected,
            DatabaseWriterRejected,
            LockError,
        ):
            raise_safe(ClaimWriterFailed())
        if decision.outcome is ClaimOutcome.REDIRECT:
            return decision
        raise_safe(ClaimWriterFailed())

    async def _retire_interruption(
        self,
        target: ClaimTarget,
        query: ClaimQuery,
        principal: Principal,
        observe: ObserveExit,
    ) -> None:
        parent = target.run
        async with self.database.read_snapshot() as reader:
            result = await interrupted_attempt(
                reader,
                parent.id,
                parent.namespace_id,
                self.limits.history,
                self.limits.worker_bytes,
            )
        if result is None or result[0].attempt.id != target.attempt.id:
            return
        proof = await observe_interruption(result[1], observe)
        if proof is None:
            return
        async with self.database.transaction() as writer:
            await require_sqlite_claim_catalog(writer)
            locks = TransitionLocks(writer)
            if await locks.acquire_run(parent.id, wait=False):
                context = self._context(writer, locks, parent)
                await locks.acquire_scopes(context.capacity_scopes("local"))
                await self._guard(writer, query, principal)
                await close_interrupted_attempt(
                    context, self.limits.history, self.limits.worker_bytes, proof
                )

    async def _eligible(
        self,
        attempt_id: str,
        query: ClaimQuery,
        principal: Principal,
    ) -> tuple[ClaimTarget, SelectedClaim | None] | None:
        async with self.database.read_transaction() as reader:
            await require_sqlite_claim_catalog(reader)
            target = await claim_target(
                reader, attempt_id, self.limits.snapshot.sources
            )
            if (
                target is None
                or (target.body is not None and not self.subgraphs)
                or target.run.namespace_id
                not in {grant.namespace_id for grant in principal.namespaces}
                or (self.team is not None and not self.team.matches(query))
                or not await GraphAccounts().permits_claim(
                    reader,
                    target.run.namespace_id,
                    target.run.graph_id,
                    target.run.id,
                    team=self.team is not None,
                    recorded=self.team.recorded_claim if self.team else None,
                    lock=False,
                )
            ):
                return None
        saved = target.attempt
        now = normalise_timestamp(self.clock.now())
        if (
            saved.worker_id == query.worker_id
            and saved.current_dispatcher_open is None
            and saved.lease_until is not None
            and saved.lease_until > now
        ):
            return target, None
        if self.personal_exit is not None and saved.lease_epoch:
            if (
                target.run.status == "cancelled"
                and saved.runtime == query.runtime == "local"
                and saved.execution_domain_id == query.execution_domain_id
                and saved.worker_id == query.worker_id
                and saved.lease_until is None
                and saved.recovery_required
            ):
                await self._retire_interruption(
                    target, query, principal, self.personal_exit
                )
            return None
        if (
            saved.runtime != query.runtime
            or (
                saved.status not in ACTIVE_ATTEMPT_STATUSES
                and not saved.recovery_required
            )
            or (saved.lease_until is not None and saved.lease_until > now)
            or saved.execution_domain_id not in (None, query.execution_domain_id)
        ):
            return None
        try:
            prepared = await self._prepare(target)
        except UnsupportedTeamPolicy:
            return None
        if prepared.snapshot.has_subgraph and not self.subgraphs:
            return None
        return target, prepared

    async def _reserve(
        self,
        attempt_id: str,
        query: ClaimQuery,
        principal: Principal,
        scan: ClaimScan,
    ) -> ClaimDecision:
        candidate = await self._eligible(attempt_id, query, principal)
        if candidate is None:
            return ClaimDecision(ClaimOutcome.INELIGIBLE)
        target, prepared = candidate
        run_expiry = False
        try:
            async with self.database.transaction() as writer:
                await require_sqlite_claim_catalog(writer)
                locks = TransitionLocks(writer)
                if not await locks.acquire_run(target.run.id, wait=False):
                    return ClaimDecision(ClaimOutcome.INELIGIBLE)
                decision = await claim_attempt(
                    self._context(writer, locks, target.run),
                    attempt_id,
                    query,
                    principal,
                    prepared,
                    self.limits.snapshot.sources,
                    self.limits.history,
                    self.limits.worker_bytes,
                    self.uncertainty,
                    team=self.team,
                )
                if decision.outcome in (
                    ClaimOutcome.REDIRECT,
                    ClaimOutcome.DEADLINE_CROSSED,
                ):
                    await complete(writer.rollback())
                if decision.outcome is ClaimOutcome.GRANTED:
                    await self._advance(writer, query, scan, attempt_id)
                if decision.outcome in (
                    ClaimOutcome.GRANTED,
                    ClaimOutcome.MAINTAINED,
                    ClaimOutcome.EXPIRE,
                ):
                    await self._seen(writer, query)
                run_expiry = decision.run_expiry
        except BaseException as writer_error:
            if run_expiry:
                try:
                    await complete(self._finish_expiry(target.run))
                except BaseException as continuation_error:
                    raise writer_error from continuation_error
            raise
        if run_expiry:
            await complete(self._finish_expiry(target.run))
        if decision.outcome is ClaimOutcome.GRANTED:
            self._remember_sweep(query, scan, attempt_id)
        if decision.outcome is ClaimOutcome.DEADLINE_CROSSED:
            return await self._settle_deadline_refusal(
                target, query, principal, prepared
            )
        return decision

    async def _empty(
        self,
        query: ClaimQuery,
        principal: Principal,
        scan: ClaimScan,
        position: str | None,
    ) -> ClaimDecision:
        async with self.database.transaction() as writer:
            await self._guard(writer, query, principal)
            await require_sqlite_claim_catalog(writer)
            receipt = await claim_receipt(
                writer, query, self.limits.history.dispatcher_row
            )
            if receipt is not None:
                await complete(writer.rollback())
                return ClaimDecision(ClaimOutcome.REDIRECT, redirect=receipt.attempt_id)
            await self._advance(writer, query, scan, position)
            await self._seen(writer, query)
        self._remember_sweep(query, scan, position)
        return ClaimDecision(ClaimOutcome.INELIGIBLE)

    async def _replay_facts(
        self,
        reader: AsyncConnection,
        query: ClaimQuery,
        principal: Principal,
        admit: Callable[[], None] | None = None,
    ) -> tuple[ClaimReplayAuthority, FirstClaimBasis | None]:
        authority = await claim_replay_authority(
            reader,
            query,
            principal,
            self.limits.worker_bytes,
            self.limits.history.dispatcher_row,
            self.limits.snapshot.sources,
            self.clock,
            team=self.team,
        )
        if authority.target.body is not None and not self.subgraphs:
            raise ClaimAccessRejected("stale")
        if admit is not None:
            admit()
        available = await first_claim_basis_available(reader)
        receipt = authority.receipt
        basis = await read_first_claim_basis(reader, receipt.id) if available else None
        if basis is not None and (
            receipt.mode != "execute" or receipt.prefix_count != 1
        ):
            raise ClaimSourcesRejected()
        return authority, basis

    async def replay(
        self,
        query: ClaimQuery,
        principal: Principal,
        *,
        admit: Callable[[], None] | None = None,
    ) -> ClaimDelivery:
        self.limits.snapshot.admit(extra_bytes=self.limits.replay_bytes)
        deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
        with observe_claim_snapshot():
            async with self.database.read_snapshot(deadline=deadline) as reader:
                initial, basis = await self._replay_facts(
                    reader, query, principal, admit
                )
                acquired = await acquire_claim_snapshot_sources(
                    reader,
                    initial.target.binding(),
                    self.limits.snapshot,
                    deadline=deadline,
                )
                if (
                    basis is not None
                    and basis.source_revision > acquired.sources.revision
                ):
                    raise ClaimSourcesRejected()
        snapshot = self._prepare_snapshot(initial.target, acquired, basis)
        if snapshot.has_subgraph and not self.subgraphs:
            raise ClaimAccessRejected("stale")
        del acquired
        original_deadline = initial.target.attempt.deadline
        prepared = prepare_selected_claim(snapshot, None, original_deadline)
        deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
        async with self.database.read_snapshot(deadline=deadline) as reader:
            final, final_basis = await self._replay_facts(reader, query, principal)
            if (
                final.receipt != initial.receipt
                or final.incarnation != initial.incarnation
                or final_basis != basis
                or final.target.attempt.deadline != original_deadline
                or final.target.binding() != snapshot.sources.binding
            ):
                raise ClaimSourcesRejected()
            if snapshot.has_subgraph and final.receipt.mode == "execute":
                self._require_replayable_subgraph(final.target, original_deadline)
            if (
                not await claim_inputs_current(
                    reader,
                    snapshot,
                    number=final.target.attempt.number,
                    replay=True,
                    cleanup=final.receipt.mode == "recover"
                    and final.target.attempt.desired_state == "cancel",
                )
                or not await claim_sources_current(
                    reader, snapshot.sources, self.limits.snapshot.sources
                )
                or not await claim_policy_current(
                    reader, final.target.run.namespace_id, snapshot.policy_revision
                )
            ):
                raise ClaimSourcesRejected()
        if self.team is not None:
            self.team.require_match(query)
        return deliver_claim_replay(query, final, prepared)

    def _require_replayable_subgraph(
        self, target: ClaimTarget, original_deadline: datetime | None
    ) -> None:
        if (
            target.run.status != "running"
            or target.run.deadline_expired_at is not None
            or target.node.status not in ("queued", "running")
            or target.attempt.deadline_expired_at is not None
            or (
                original_deadline is not None
                and original_deadline <= normalise_timestamp(self.clock.now())
            )
            or target.attempt.desired_state != "run"
            or target.node.current_attempt_id != target.attempt.id
        ):
            raise ClaimSourcesRejected()

    async def _scan(
        self, reader: AsyncConnection, query: ClaimQuery, cursor: ClaimCursor
    ) -> ClaimScan:
        legacy = await unknown_worker_slot(reader, query.worker_id, self.clock.now())
        if legacy is not None:
            return ClaimScan(cursor, (legacy,), None, legacy=True)
        saved = self._sweeps.get((query.worker_id, query.incarnation_id))
        bound, extended = saved.resume(cursor) if saved is not None else (None, False)
        candidates, ceiling = await claim_sweep_page(
            reader, query.runtime, cursor.claim_cursor, bound
        )
        if bound is not None and ceiling != bound:
            extended = False
        return ClaimScan(cursor, candidates, ceiling, extended=extended)

    def _remember_sweep(
        self, query: ClaimQuery, scan: ClaimScan, position: str | None
    ) -> None:
        if scan.legacy:
            return
        key = query.worker_id, query.incarnation_id
        generation = scan.cursor.claim_cursor_generation + 1
        saved = self._sweeps.get(key)
        if saved is not None and saved.generation >= generation:
            return
        self._sweeps.pop(key, None)
        if scan.ceiling is not None and position is not None:
            self._sweeps[key] = ClaimSweep(
                generation, position, scan.ceiling, scan.extended
            )
            if len(self._sweeps) > _MAX_CACHED_SWEEPS:
                self._sweeps.popitem(last=False)

    async def _select(
        self, query: ClaimQuery, principal: Principal, scan: ClaimScan
    ) -> ClaimDecision:
        position = scan.cursor.claim_cursor if scan.legacy else None
        for attempt_id in scan.candidates:
            if not scan.legacy:
                position = attempt_id
            try:
                result = await self._reserve(attempt_id, query, principal, scan)
            except (ClaimWriterFailed, HistoryWriterFailed):
                raise
            except (ClaimSourcesRejected, GrantHistoryRejected) as error:
                clear_exception_details(error)
                result = None
            if result is None:
                try:
                    terminal = await self._empty(query, principal, scan, position)
                except ClaimCursorChanged:
                    raise_safe(ClaimSourcesRejected())
                if terminal.outcome is ClaimOutcome.REDIRECT:
                    return terminal
                raise_safe(ClaimSourcesRejected())
            if result.outcome is not ClaimOutcome.INELIGIBLE:
                return result
        return await self._empty(query, principal, scan, position)

    async def _poll(
        self, query: ClaimQuery, principal: Principal, admit: Callable[[], None] | None
    ) -> ClaimDelivery | None:
        if query.runtime not in self.runtimes:
            raise ClaimAccessRejected("forbidden")
        async with self.database.read_transaction() as reader:
            await claim_worker(reader, query, principal, self.limits.worker_bytes)
            await require_sqlite_claim_catalog(reader)
            cursor = await self._cursor(reader, query)
            timing = _CLAIM_RECEIPT_LOOKUP.get()
            if timing is not None:
                timing.entered_at = asyncio.get_running_loop().time()
            receipt = await claim_receipt(
                reader, query, self.limits.history.dispatcher_row
            )
            if receipt is None:
                await first_claim_basis_available(reader)
                if admit is not None:
                    admit()
                scan = await self._scan(reader, query, cursor)
            else:
                scan = None
        if timing is not None:
            timing.settled = (asyncio.get_running_loop().time(), receipt is not None)
        if scan is None:
            return await self.replay(query, principal, admit=admit)
        result = await self._select(query, principal, scan)
        if result.outcome is ClaimOutcome.REDIRECT:
            return await self.replay(query, principal)
        if result.delivery is not None and self.team is not None:
            self.team.require_match(query)
        return result.delivery

    async def poll(
        self,
        query: ClaimQuery,
        principal: Principal,
        *,
        admit: Callable[[], None] | None = None,
    ) -> ClaimDelivery | None:
        try:
            return await self._poll(query, principal, admit)
        except ClaimCursorChanged:
            return None
        except RetryHistoryUnavailable:
            raise_safe(RetryHistoryUnavailable())
        except ClaimAccessRejected:
            raise
        except asyncio.CancelledError as error:
            clear_exception_details(error)
            raise
        except (
            DatabaseSnapshotRejected,
            SQLAlchemyError,
            OSError,
            ValueError,
            TypeError,
            OverflowError,
        ):
            raise_safe(ClaimSourcesRejected())
        finally:
            del query, principal
