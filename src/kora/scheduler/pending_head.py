import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from kora.db.connection import (
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.identifiers import Clock, IdentifierGenerator
from kora.db.pending_head_discovery import PendingHeadCandidate, PendingHeadPage
from kora.engine.bound_approval import (
    BoundApprovalConflict,
    BoundApprovalInvalid,
    HeadReader,
    observe_pending_head,
)
from kora.engine.locks import LockError
from kora.ir.vcs_ref import VcsRef
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError

MAX_CREDIT_POOL_CAPACITY: int = 64
MAX_TICK_BUDGET: int = 100
PENDING_HEAD_COMPONENT: str = CATALOG.register_component("scheduler")
PENDING_HEAD_CHECKED: EventSpec = CATALOG.register(
    EventSpec(
        "scheduler.pending_head.checked",
        PENDING_HEAD_COMPONENT,
        Level.DEBUG,
        "pending_head approval check finished",
        {"outcome": FieldKind.STRING},
    )
)


class _CreditExhausted(Exception):
    pass


class ObservationCreditPool:
    """Bounded concurrency credit pool guarding physical VCS head_sha calls."""

    def __init__(self, capacity: int = 4) -> None:
        if type(capacity) is not int or not 1 <= capacity <= MAX_CREDIT_POOL_CAPACITY:
            raise ValueError("observation credit pool capacity must be 1 to 64")
        self._capacity = capacity
        self._in_use = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def available(self) -> int:
        return self._capacity - self._in_use

    def try_acquire(self) -> bool:
        """Reserve one physical observation credit without blocking."""
        if self._in_use >= self._capacity:
            return False
        self._in_use += 1
        return True

    def release(self) -> None:
        """Release one previously reserved physical observation credit."""
        if self._in_use <= 0:
            raise RuntimeError("observation credit pool released with no active credit")
        self._in_use -= 1


class _TickBudget:
    def __init__(self, limit: int) -> None:
        self.remaining = limit

    def try_consume(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


class _CreditBoundHeadReader:
    def __init__(
        self,
        inner: HeadReader,
        pool: ObservationCreditPool,
        budget: _TickBudget,
    ) -> None:
        self._inner = inner
        self._pool = pool
        self._budget = budget
        self.consumed = False

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        if not self._budget.try_consume():
            raise _CreditExhausted()
        if not self._pool.try_acquire():
            self._budget.remaining += 1
            raise _CreditExhausted()
        self.consumed = True
        try:
            return await self._inner.head_sha(ref, ctx)
        finally:
            self._pool.release()


@dataclass(frozen=True, slots=True)
class PendingHeadBatchResult:
    """Outcome summary of processing one discovered pending_head page."""

    changed: bool
    deferred: bool
    rewind_cursor: str | None
    rewind_ceiling: str | None
    physical_calls: int


def _emit_checked(outcome: str) -> None:
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(PENDING_HEAD_COMPONENT).emit(
            PENDING_HEAD_CHECKED, outcome=outcome
        )


class PendingHeadObserver:
    """Scheduler observer executing bounded pending_head checks outside DB locks."""

    def __init__(
        self,
        database: Database,
        vcs: HeadReader,
        vcs_context: Callable[[], ProtocolContext],
        clock: Clock,
        identifiers: IdentifierGenerator,
        *,
        pool: ObservationCreditPool | None = None,
        per_tick_budget: int | None = None,
    ) -> None:
        resolved_pool = ObservationCreditPool() if pool is None else pool
        resolved_budget = (
            resolved_pool.capacity if per_tick_budget is None else per_tick_budget
        )
        if (
            type(resolved_budget) is not int
            or not 1 <= resolved_budget <= MAX_TICK_BUDGET
        ):
            raise ValueError("pending_head per_tick_budget must be 1 to 100")
        self.database = database
        self.vcs = vcs
        self.vcs_context = vcs_context
        self.clock = clock
        self.identifiers = identifiers
        self.pool = resolved_pool
        self.per_tick_budget = resolved_budget

    async def _check_one(
        self, candidate: PendingHeadCandidate, budget: _TickBudget
    ) -> tuple[str, bool]:
        reader = _CreditBoundHeadReader(self.vcs, self.pool, budget)
        try:
            outcome = await observe_pending_head(
                self.database,
                candidate.namespace_id,
                candidate.approval_id,
                reader,
                self.vcs_context(),
                self.clock,
                self.identifiers,
                wait_for_lock=False,
            )
        except _CreditExhausted:
            _emit_checked("deferred")
            return "deferred", reader.consumed
        except BoundApprovalConflict:
            _emit_checked("conflict")
            return "conflict", reader.consumed
        except BoundApprovalInvalid:
            _emit_checked("invalid")
            return "invalid", reader.consumed
        except (DatabaseSnapshotRejected, DatabaseWriterRejected, LockError):
            _emit_checked("transient_db_error")
            return "transient_db_error", reader.consumed
        except KoraProtocolError:
            _emit_checked("vcs_error")
            return "vcs_error", reader.consumed
        _emit_checked(outcome.status)
        return outcome.status, reader.consumed

    async def process_page(
        self,
        page: PendingHeadPage,
        stopped: Callable[[], bool],
    ) -> PendingHeadBatchResult:
        """Process one page of pending commit-bound approvals with bounded credits."""
        candidates = page.candidates
        if not candidates:
            return PendingHeadBatchResult(False, False, None, None, 0)
        budget = _TickBudget(self.per_tick_budget)
        changed = False
        physical_calls = 0
        earliest_deferred: int | None = None
        index = 0
        in_flight: dict[asyncio.Task[tuple[str, bool]], int] = {}
        try:
            while index < len(candidates) or in_flight:
                while (
                    not stopped()
                    and earliest_deferred is None
                    and index < len(candidates)
                    and len(in_flight) < self.pool.capacity
                    and self.pool.available > 0
                    and physical_calls + len(in_flight) < self.per_tick_budget
                ):
                    task = asyncio.create_task(
                        self._check_one(candidates[index], budget)
                    )
                    in_flight[task] = index
                    index += 1
                if not in_flight:
                    break
                if stopped():
                    break
                done, _ = await asyncio.wait(
                    in_flight, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    position = in_flight.pop(task)
                    status, consumed = task.result()
                    if consumed:
                        physical_calls += 1
                    if status == "invalidated":
                        changed = True
                    elif status == "deferred" and (
                        earliest_deferred is None or position < earliest_deferred
                    ):
                        earliest_deferred = position
        finally:
            pending = tuple(in_flight)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if earliest_deferred is None and index < len(candidates):
            earliest_deferred = index
        if earliest_deferred is not None:
            rewind_cursor = (
                candidates[earliest_deferred - 1].approval_id
                if earliest_deferred > 0
                else None
            )
            rewind_ceiling = (
                page.ceiling if page.ceiling is not None else candidates[-1].approval_id
            )
            return PendingHeadBatchResult(
                changed, True, rewind_cursor, rewind_ceiling, physical_calls
            )
        return PendingHeadBatchResult(changed, False, None, None, physical_calls)
