import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.graph_physical_queries import (
    ATTEMPTS,
    NODES,
    RunningRun,
    Seek,
    Source,
    owned_runs,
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


def _check(budget: PhysicalReadBudget) -> None:
    if asyncio.get_running_loop().time() >= budget.deadline:
        raise PhysicalWorkLimit()


async def _encoding(connection: AsyncConnection) -> str:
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
    if source is ATTEMPTS:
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


async def _batches(
    connection: AsyncConnection,
    source: Source,
    owners: Sequence[str],
    budget: PhysicalReadBudget,
    encoding: str,
) -> AsyncIterator[list[tuple[object, ...]]]:
    pending: dict[str, str | int | None] = dict.fromkeys(owners)
    while pending:
        _check(budget)
        capacity = min(BATCH, budget.remaining)
        if capacity <= 0:
            raise PhysicalWorkLimit()
        continued = next(iter(pending.values())) is not None
        selected = [
            owner
            for owner, after in pending.items()
            if (after is not None) == continued
        ][:capacity]
        limit = capacity // len(selected)
        seeks = [Seek(owner, pending.pop(owner), limit) for owner in selected]
        rows = await read_batch(connection, source, seeks)
        budget.remaining -= len(rows)
        _check(budget)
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


async def _attempts(
    connection: AsyncConnection,
    nodes: dict[str, str],
    decisions: dict[str, bool],
    budget: PhysicalReadBudget,
    encoding: str,
) -> None:
    async for rows in _batches(connection, ATTEMPTS, list(nodes), budget, encoding):
        for node, _, status, execution, recovery in rows:
            if (
                not isinstance(node, str)
                or status is None
                or execution is None
                or recovery is None
            ):
                raise PhysicalWorkRejected()
            if status or execution or recovery:
                decisions[nodes[node]] = True
        del rows


async def read_graph_physical_work(
    connection: AsyncConnection,
    namespace_id: str,
    runs: Sequence[RunningRun],
    budget: PhysicalReadBudget,
) -> dict[str, bool]:
    _check(budget)
    if len(runs) > BATCH:
        raise PhysicalWorkLimit()
    decisions = dict.fromkeys((run.run_id for run in runs), False)
    if (
        not is_identifier(namespace_id)
        or len(decisions) != len(runs)
        or not all(is_identifier(key) for run in runs for key in run)
    ):
        raise PhysicalWorkRejected()
    if not runs:
        return decisions
    charge = OWNER_ROWS * len(runs)
    if charge > budget.remaining:
        raise PhysicalWorkLimit()
    budget.remaining -= charge
    if not await owned_runs(connection, namespace_id, runs):
        raise PhysicalWorkRejected()
    _check(budget)
    encoding = await _encoding(connection)
    async for rows in _batches(connection, NODES, list(decisions), budget, encoding):
        nodes: dict[str, str] = {}
        for run_id, _, node_id in rows:
            if (
                not isinstance(run_id, str)
                or not isinstance(node_id, str)
                or not is_identifier(node_id)
            ):
                raise PhysicalWorkRejected()
            nodes[node_id] = run_id
        del rows
        await _attempts(connection, nodes, decisions, budget, encoding)
    _check(budget)
    return decisions
