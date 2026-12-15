import asyncio
from bisect import insort
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.attempt_capacity import RECOVERY_SAMPLE_SIZE, RunRecovery
from kora.db.graph_physical_queries import (
    ATTEMPTS,
    NODES,
    RECOVERY_ATTEMPTS,
    RESERVATIONS,
    RunningRun,
    Seek,
    Source,
    owner_facts,
    read_batch,
)
from kora.db.identifiers import is_identifier
from kora.db.types import PATH_LENGTH, SQLITE

BATCH = 100
OWNER_ROWS = 3


class PhysicalReadBudget(Protocol):
    remaining: int
    deadline: float


class PhysicalWorkRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid physical work source")


class PhysicalWorkLimit(ValueError):
    def __init__(self) -> None:
        super().__init__("physical work read budget exhausted")


def check_budget(budget: PhysicalReadBudget) -> None:
    if asyncio.get_running_loop().time() >= budget.deadline:
        raise PhysicalWorkLimit()


async def read_encoding(connection: AsyncConnection) -> str:
    if connection.dialect.name != SQLITE:
        return "UTF-8"
    with await connection.execute(text("PRAGMA encoding")) as result:
        encoding: object = result.scalar_one()
    if not isinstance(encoding, str) or encoding not in (
        "UTF-8",
        "UTF-16le",
        "UTF-16be",
    ):
        raise PhysicalWorkRejected()
    return encoding


def _position(source: Source, value: object, encoding: str) -> str | int:
    if source.open_waits:
        if not isinstance(value, str) or not is_identifier(value):
            raise PhysicalWorkRejected()
        return value
    if source.numeric_key:
        if not isinstance(value, int) or value < 1:
            raise PhysicalWorkRejected()
        return value
    if isinstance(value, bytes):
        try:
            value = value.decode(encoding)
        except UnicodeDecodeError:
            value = None
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= PATH_LENGTH
        or "\x00" in value
    ):
        raise PhysicalWorkRejected()
    return value


async def read_batches(
    connection: AsyncConnection,
    source: Source,
    owners: Sequence[str],
    budget: PhysicalReadBudget,
    encoding: str,
) -> AsyncIterator[list[tuple[object, ...]]]:
    pending: dict[str, str | int | None] = dict.fromkeys(owners)
    while pending:
        check_budget(budget)
        capacity = min(BATCH, budget.remaining)
        if capacity <= 0:
            raise PhysicalWorkLimit()
        continued = next(iter(pending.values())) is not None
        width = BATCH // 2 if source.open_waits else BATCH
        selected = [
            owner
            for owner, after in pending.items()
            if (after is not None) == continued
        ][:width]
        limit = 2 if source.open_waits else max(1, capacity // len(selected))
        seeks = [Seek(owner, pending.pop(owner), limit) for owner in selected]
        rows = await read_batch(connection, source, seeks, capacity)
        budget.remaining -= len(rows)
        check_budget(budget)
        counts: Counter[str] = Counter()
        for owner, key, *_ in rows:
            if not isinstance(owner, str):
                raise PhysicalWorkRejected()
            position = _position(source, key, encoding)
            counts[owner] += 1
            if counts[owner] == limit:
                pending[owner] = position
        if rows:
            yield rows
        del rows
        if budget.remaining == 0:
            raise PhysicalWorkLimit()


@dataclass(slots=True)
class RunAttemptFacts:
    execution_reserved: bool = False
    recovery_count: int = 0
    sample: list[str] = field(default_factory=list[str])

    def add_recovery(self, identity: object) -> None:
        if not isinstance(identity, str) or not is_identifier(identity):
            raise PhysicalWorkRejected()
        self.recovery_count += 1
        if len(self.sample) == RECOVERY_SAMPLE_SIZE:
            if identity >= self.sample[-1]:
                return
            self.sample.pop()
        insort(self.sample, identity)

    def recovery(self) -> RunRecovery:
        return RunRecovery(self.recovery_count, tuple(self.sample))


async def read_attempts(
    connection: AsyncConnection,
    nodes: dict[str, str],
    decisions: dict[str, bool],
    budget: PhysicalReadBudget,
    encoding: str,
    *,
    facts: dict[str, RunAttemptFacts] | None = None,
) -> None:
    source = ATTEMPTS if facts is None else RECOVERY_ATTEMPTS
    async for rows in read_batches(connection, source, list(nodes), budget, encoding):
        for node, _, status, execution, recovery, *identity in rows:
            if (
                not isinstance(node, str)
                or status is None
                or execution is None
                or recovery is None
            ):
                raise PhysicalWorkRejected()
            run_id = nodes[node]
            if status or execution or recovery:
                decisions[run_id] = True
            if facts is not None:
                if status:
                    facts[run_id].execution_reserved = True
                if recovery:
                    facts[run_id].add_recovery(identity[0])
        del rows


async def check_run_owners(
    connection: AsyncConnection,
    namespace_id: str,
    runs: Sequence[RunningRun],
    budget: PhysicalReadBudget,
    *,
    pinned: bool,
) -> tuple[tuple[RunningRun, ...], dict[str, int]]:
    check_budget(budget)
    if len(runs) > BATCH:
        raise PhysicalWorkLimit()
    selected = tuple(runs)
    keys = {run.run_id for run in selected}
    if (
        not is_identifier(namespace_id)
        or len(keys) != len(selected)
        or not all(is_identifier(key) for run in selected for key in run)
    ):
        raise PhysicalWorkRejected()
    if not selected:
        return selected, {}
    charge = OWNER_ROWS * len(selected)
    if charge > budget.remaining:
        raise PhysicalWorkLimit()
    budget.remaining -= charge
    numbers = await owner_facts(connection, namespace_id, selected, pinned=pinned)
    if numbers is None:
        raise PhysicalWorkRejected()
    check_budget(budget)
    return selected, numbers


def node_rows(
    rows: list[tuple[object, ...]],
) -> Iterator[tuple[str, str, list[object]]]:
    for run_id, _, node_id, *fields in rows:
        if (
            not isinstance(run_id, str)
            or not isinstance(node_id, str)
            or not is_identifier(node_id)
        ):
            raise PhysicalWorkRejected()
        yield run_id, node_id, fields


async def reserved_runs(
    connection: AsyncConnection,
    run_ids: Sequence[str],
    budget: PhysicalReadBudget,
    encoding: str,
) -> set[str]:
    reserved: set[str] = set()
    async for rows in read_batches(connection, NODES, run_ids, budget, encoding):
        nodes = {node: run for run, node, _ in node_rows(rows)}
        del rows
        async for attempts in read_batches(
            connection, RESERVATIONS, list(nodes), budget, encoding
        ):
            for node, _, active in attempts:
                if not isinstance(node, str) or active is None:
                    raise PhysicalWorkRejected()
                if active:
                    reserved.add(nodes[node])
            del attempts
    return reserved


async def read_graph_physical_work(
    connection: AsyncConnection,
    namespace_id: str,
    runs: Sequence[RunningRun],
    budget: PhysicalReadBudget,
) -> dict[str, bool]:
    selected, _ = await check_run_owners(
        connection, namespace_id, runs, budget, pinned=False
    )
    if not selected:
        return {}
    decisions = dict.fromkeys((run.run_id for run in selected), False)
    encoding = await read_encoding(connection)
    async for rows in read_batches(
        connection, NODES, list(decisions), budget, encoding
    ):
        nodes = {node: run for run, node, _ in node_rows(rows)}
        del rows
        await read_attempts(connection, nodes, decisions, budget, encoding)
    check_budget(budget)
    return decisions
