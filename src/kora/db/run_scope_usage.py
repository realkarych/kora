import asyncio
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncResult
from sqlalchemy.sql import Executable

from kora.db.completion import complete
from kora.db.graph_physical_work import (
    BATCH,
    OWNER_ROWS,
    PhysicalReadBudget,
    PhysicalWorkLimit,
    PhysicalWorkRejected,
    check_budget,
    read_encoding,
    reserved_runs,
)
from kora.db.identifiers import is_identifier
from kora.db.known_run_queries import RUN_STATUSES, run_text, run_time
from kora.db.maintenance import NativeReadUnavailable
from kora.db.run_scope_usage_queries import SIBLINGS
from kora.db.tables import OUTSTANDING_RUN_STATUSES
from kora.db.types import POSTGRESQL, SQLITE

if TYPE_CHECKING:
    from kora.db.connection import PostgresAdapter
    from kora.db.known_run_observation import KnownRunObservation

ASYNCPG_PREFETCH = 50
SQLITE_LOOKAHEAD = 1


@dataclass(frozen=True, slots=True)
class RunScopeUsage:
    namespace_outstanding_used: int
    graph_execution_runs_used: dict[str, int]


@dataclass(frozen=True, slots=True)
class Sibling:
    run_id: str
    graph_id: str
    pending_running_or_held: bool


def _sibling(row: Sequence[object], encoding: str) -> Sibling:
    key, graph, version, state, held, unheld, owner, number = row
    run_id = run_text(key, encoding)
    graph_id = run_text(graph, encoding)
    status = run_text(state, encoding)
    if (
        not owner
        or number is None
        or not is_identifier(run_id)
        or not is_identifier(graph_id)
        or not is_identifier(run_text(version, encoding))
        or status not in RUN_STATUSES
    ):
        raise PhysicalWorkRejected()
    if not unheld:
        run_time(held, encoding)
    return Sibling(run_id, graph_id, status in OUTSTANDING_RUN_STATUSES or not unheld)


def _batch_size(sqlite: bool, unfetched: int, remaining: int) -> int:
    available = remaining // OWNER_ROWS
    if unfetched <= available:
        return min(BATCH, unfetched)
    if sqlite:
        available -= SQLITE_LOOKAHEAD
    elif available < ASYNCPG_PREFETCH:
        raise PhysicalWorkLimit()
    if available < 1:
        raise PhysicalWorkLimit()
    return min(BATCH, available)


async def _count_siblings(
    connection: AsyncConnection,
    result: AsyncResult[*tuple[object, ...]],
    unfetched: int,
    graphs: dict[str, int],
    budget: PhysicalReadBudget,
    encoding: str,
) -> int:
    sqlite = connection.dialect.name == SQLITE
    outstanding = 0
    while True:
        check_budget(budget)
        size = _batch_size(sqlite, unfetched, budget.remaining)
        rows = await result.fetchmany(size)
        budget.remaining -= len(rows) * OWNER_ROWS
        check_budget(budget)
        unfetched -= len(rows)
        if not unfetched:
            raise PhysicalWorkLimit()
        exhausted = len(rows) < size
        lookahead = OWNER_ROWS * SQLITE_LOOKAHEAD if sqlite and not exhausted else 0
        budget.remaining -= lookahead
        siblings = [_sibling(row, encoding) for row in rows]
        del rows
        needed = [
            run.run_id
            for run in siblings
            if run.graph_id in graphs or not run.pending_running_or_held
        ]
        reserved = await reserved_runs(connection, needed, budget, encoding)
        outstanding += _add_usage(graphs, siblings, reserved)
        del siblings, needed, reserved
        check_budget(budget)
        if exhausted:
            return outstanding
        budget.remaining += lookahead


def _add_usage(
    graphs: dict[str, int], siblings: Sequence[Sibling], reserved: set[str]
) -> int:
    outstanding = 0
    for run in siblings:
        executing = run.run_id in reserved
        if executing and run.graph_id in graphs:
            graphs[run.graph_id] += 1
        if executing or run.pending_running_or_held:
            outstanding += 1
    return outstanding


@asynccontextmanager
async def usage_rows(
    connection: AsyncConnection, statement: Executable, parameters: Mapping[str, object]
) -> AsyncGenerator[AsyncResult[*tuple[object, ...]]]:
    driver_errors: tuple[type[Exception], ...] = ()
    if connection.dialect.name == POSTGRESQL:
        adapter = cast("PostgresAdapter", connection.dialect.loaded_dbapi)
        driver_errors = (adapter.asyncpg.PostgresError,)
    try:
        result = await connection.stream(
            statement, parameters, execution_options={"yield_per": BATCH}
        )
        try:
            yield result
        except asyncio.CancelledError:
            try:
                await complete(result.close())
            except asyncio.CancelledError:
                pass
            raise
        finally:
            if not result.closed:
                await complete(result.close())
    except driver_errors:
        raise NativeReadUnavailable() from None


async def read_checked_scope_usage(
    connection: AsyncConnection,
    selected: Sequence["KnownRunObservation"],
    budget: PhysicalReadBudget,
) -> RunScopeUsage:
    check_budget(budget)
    if len(selected) > BATCH:
        raise PhysicalWorkLimit()
    if not selected:
        raise PhysicalWorkRejected()
    namespace = selected[0].namespace_id
    excluded = {item.run_id for item in selected}
    if len(excluded) != len(selected) or any(
        item.namespace_id != namespace for item in selected
    ):
        raise PhysicalWorkRejected()
    graphs = dict.fromkeys((item.graph_id for item in selected), 0)
    outstanding = 0
    for item in selected:
        graphs[item.graph_id] += int(item.execution_reserved)
        outstanding += int(item.outstanding)
    capacity = budget.remaining // OWNER_ROWS
    if capacity < 1:
        raise PhysicalWorkLimit()
    encoding = await read_encoding(connection)
    check_budget(budget)
    async with usage_rows(
        connection,
        SIBLINGS[connection.dialect.name == SQLITE],
        {"ns": namespace, "selected": tuple(excluded), "capacity": capacity},
    ) as result:
        outstanding += await _count_siblings(
            connection, result, capacity, graphs, budget, encoding
        )
    check_budget(budget)
    return RunScopeUsage(outstanding, graphs)
