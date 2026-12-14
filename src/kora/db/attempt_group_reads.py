import asyncio
from bisect import bisect_left
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.attempt_group_queries import probe_flags, read_ranges
from kora.db.connection import (
    Database,
    DatabaseClosedError,
    DatabaseSnapshotRejected,
    require_snapshot_time,
)
from kora.db.graph_physical_work import (
    BATCH,
    PhysicalReadBudget,
    PhysicalWorkLimit,
    PhysicalWorkRejected,
)
from kora.db.identifiers import is_identifier
from kora.db.types import SQLITE
from kora.observability.errors import clear_exception_details


@dataclass(slots=True, repr=False)
class AttemptGroupSnapshot:
    connection: AsyncConnection
    budget: PhysicalReadBudget
    settled: bool = field(default=False, init=False)


@asynccontextmanager
async def attempt_group_snapshot(
    database: Database, budget: PhysicalReadBudget
) -> AsyncGenerator[AttemptGroupSnapshot]:
    async with database.read_snapshot(deadline=budget.deadline) as connection:
        snapshot = AttemptGroupSnapshot(connection, budget)
        yield snapshot
    snapshot.settled = True


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedAttemptGroup:
    snapshot: AttemptGroupSnapshot
    nodes: tuple[str, ...]

    @property
    def connection(self) -> AsyncConnection:
        return self.snapshot.connection

    @property
    def budget(self) -> PhysicalReadBudget:
        return self.snapshot.budget


@dataclass(frozen=True, slots=True, repr=False)
class AttemptInterval:
    after: str
    ceiling: str


@dataclass(frozen=True, slots=True, order=True, repr=False)
class RetainedAttempt:
    attempt_id: str
    node_id: str
    recovery_required: bool


@dataclass(frozen=True, slots=True, repr=False)
class AttemptGroupObservation:
    ceiling: str | None
    attempts: tuple[RetainedAttempt, ...]
    extra_id: str | None


@dataclass(slots=True, repr=False)
class _Selection:
    limit: int
    recovery_required: bool | None
    ceiling: str | None
    attempts: list[RetainedAttempt] = field(default_factory=list[RetainedAttempt])
    extra_id: str | None = None

    def admit(self, candidate: RetainedAttempt) -> None:
        key = candidate.attempt_id
        if self.ceiling is None or key > self.ceiling:
            self.ceiling = key
        if (
            self.recovery_required is not None
            and candidate.recovery_required != self.recovery_required
        ):
            return
        position = bisect_left(self.attempts, candidate)
        if len(self.attempts) == self.limit:
            if position < self.limit:
                key = self.attempts.pop().attempt_id
            if self.extra_id is None or key < self.extra_id:
                self.extra_id = key
        if position < self.limit:
            self.attempts.insert(position, candidate)

    def discard(self) -> None:
        self.attempts.clear()
        self.ceiling = self.extra_id = None


def _check_live(budget: PhysicalReadBudget) -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
    require_snapshot_time(budget.deadline)


def _capacity(budget: PhysicalReadBudget) -> int:
    _check_live(budget)
    if budget.remaining <= 0:
        raise PhysicalWorkLimit()
    return min(BATCH, budget.remaining)


async def _check_flags(group: VerifiedAttemptGroup) -> None:
    for above in (None, 0, 1):
        offset = 0
        while offset < len(group.nodes):
            owners = group.nodes[offset : offset + _capacity(group.budget)]
            flags = await probe_flags(group.connection, owners, above)
            group.budget.remaining -= len(flags)
            _check_live(group.budget)
            if any(
                not isinstance(value, int)
                or value not in (0, 1)
                or (above is not None and value <= above)
                for value in flags
            ):
                raise PhysicalWorkRejected()
            offset += len(owners)
            del flags


def _reduce_batch(
    rows: list[tuple[object, ...]],
    starts: dict[str, str | None],
    quota: int,
    recovery: bool,
    ceiling: str | None,
    selection: _Selection,
) -> dict[str, str]:
    counts: dict[str, int] = {}
    latest: dict[str, str] = {}
    for owner, flag, key in rows:
        if (
            not isinstance(owner, str)
            or owner not in starts
            or flag != recovery
            or not isinstance(key, str)
            or not is_identifier(key)
        ):
            raise PhysicalWorkRejected()
        after = starts[owner]
        if (after is not None and key <= after) or (
            ceiling is not None and key > ceiling
        ):
            raise PhysicalWorkRejected()
        counts[owner] = counts.get(owner, 0) + 1
        latest[owner] = max(key, latest.get(owner, key))
        selection.admit(RetainedAttempt(key, owner, recovery))
    return {owner: key for owner, key in latest.items() if counts[owner] == quota}


async def _scan_group(
    group: VerifiedAttemptGroup,
    interval: AttemptInterval | None,
    selection: _Selection,
) -> None:
    if group.connection.dialect.name == SQLITE:
        await _check_flags(group)
    lower = interval.after if interval is not None else None
    upper = interval.ceiling if interval is not None else None
    for recovery in (False, True):
        pending = dict.fromkeys(group.nodes, lower)
        while pending:
            capacity = _capacity(group.budget)
            first = next(iter(pending.values()))
            owners = [
                node
                for node, start in pending.items()
                if (start is None) == (first is None)
            ][:capacity]
            starts = {node: pending.pop(node) for node in owners}
            quota = capacity // len(starts)
            rows = await read_ranges(group.connection, starts, recovery, upper, quota)
            group.budget.remaining -= len(rows)
            try:
                _check_live(group.budget)
                pending.update(
                    _reduce_batch(rows, starts, quota, recovery, upper, selection)
                )
            finally:
                rows.clear()


async def _observe(
    scope: AbstractAsyncContextManager[VerifiedAttemptGroup],
    limit: int,
    recovery_required: bool | None,
    interval: AttemptInterval | None,
) -> AttemptGroupObservation:
    if not 1 <= limit <= BATCH:
        raise PhysicalWorkLimit()
    if interval is not None and (
        not is_identifier(interval.after)
        or not is_identifier(interval.ceiling)
        or interval.after > interval.ceiling
    ):
        raise PhysicalWorkRejected()
    selection = _Selection(
        limit, recovery_required, interval.ceiling if interval else None
    )
    finished = False
    try:
        async with scope as group:
            _check_live(group.budget)
            if len(group.nodes) > BATCH:
                raise PhysicalWorkLimit()
            if len(set(group.nodes)) != len(group.nodes) or not all(
                is_identifier(node) for node in group.nodes
            ):
                raise PhysicalWorkRejected()
            await _scan_group(group, interval, selection)
            _check_live(group.budget)
            finished = True
        _check_live(group.budget)
        if not finished or not group.snapshot.settled or not group.connection.closed:
            raise PhysicalWorkRejected()
        return AttemptGroupObservation(
            selection.ceiling, tuple(selection.attempts), selection.extra_id
        )
    finally:
        selection.discard()


async def read_attempt_group(
    scope: AbstractAsyncContextManager[VerifiedAttemptGroup],
    *,
    limit: int = BATCH,
    recovery_required: bool | None = None,
    interval: AttemptInterval | None = None,
) -> AttemptGroupObservation:
    try:
        return await _observe(scope, limit, recovery_required, interval)
    except (
        asyncio.CancelledError,
        DatabaseClosedError,
        DatabaseSnapshotRejected,
        PhysicalWorkLimit,
        PhysicalWorkRejected,
    ) as error:
        clear_exception_details(error)
        raise
    finally:
        del scope, interval, recovery_required
