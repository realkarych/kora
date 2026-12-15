from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.graph_physical_queries import (
    NODE_STATUSES,
    OBSERVED_NODES,
    OPEN_WAITS,
    RunningRun,
)
from kora.db.graph_physical_work import (
    PhysicalReadBudget,
    PhysicalWorkRejected,
    RunAttemptFacts,
    check_budget,
    check_run_owners,
    node_rows,
    read_attempts,
    read_batches,
    read_encoding,
)


@dataclass(frozen=True, slots=True)
class GraphRunObservation:
    run: RunningRun
    version_number: int
    top_level_counts: dict[str, int]
    admission_waits: int
    physical_work: bool


@dataclass(frozen=True, slots=True)
class RunActivity:
    top_level_counts: dict[str, int]
    admission_waits: int
    physical_work: bool


async def _admission_waits(
    connection: AsyncConnection,
    waiting: dict[str, str],
    counts: Counter[str],
    budget: PhysicalReadBudget,
    encoding: str,
) -> None:
    seen: set[str] = set()
    async for rows in read_batches(
        connection, OPEN_WAITS, list(waiting), budget, encoding
    ):
        for node, _, admission in rows:
            if not isinstance(node, str) or node in seen or admission is None:
                raise PhysicalWorkRejected()
            seen.add(node)
            if admission:
                counts[waiting[node]] += 1
        del rows


async def read_graph_run_observations(
    connection: AsyncConnection,
    namespace_id: str,
    runs: Sequence[RunningRun],
    budget: PhysicalReadBudget,
) -> dict[str, GraphRunObservation]:
    selected, numbers = await check_run_owners(
        connection, namespace_id, runs, budget, pinned=True
    )
    if not selected:
        return {}
    activity = await read_checked_run_activity(
        connection, tuple(numbers), budget, await read_encoding(connection)
    )
    result = {
        run.run_id: GraphRunObservation(
            run,
            numbers[run.run_id],
            activity[run.run_id].top_level_counts,
            activity[run.run_id].admission_waits,
            activity[run.run_id].physical_work,
        )
        for run in selected
    }
    check_budget(budget)
    return result


async def read_checked_run_activity(
    connection: AsyncConnection,
    run_ids: tuple[str, ...],
    budget: PhysicalReadBudget,
    encoding: str,
    *,
    facts: dict[str, RunAttemptFacts] | None = None,
) -> dict[str, RunActivity]:
    physical = dict.fromkeys(run_ids, False)
    admissions: Counter[str] = Counter()
    states = {key: dict.fromkeys(NODE_STATUSES, 0) for key in run_ids}
    async for rows in read_batches(
        connection, OBSERVED_NODES, list(run_ids), budget, encoding
    ):
        nodes: dict[str, str] = {}
        waiting: dict[str, str] = {}
        for run_id, node, (top, state) in node_rows(rows):
            nodes[node] = run_id
            if top is None:
                raise PhysicalWorkRejected()
            if top:
                if not isinstance(state, str):
                    raise PhysicalWorkRejected()
                states[run_id][state] += 1
                if state == "waiting":
                    waiting[node] = run_id
        del rows
        await _admission_waits(connection, waiting, admissions, budget, encoding)
        await read_attempts(connection, nodes, physical, budget, encoding, facts=facts)
    return {
        key: RunActivity(states[key], admissions[key], physical[key]) for key in run_ids
    }
