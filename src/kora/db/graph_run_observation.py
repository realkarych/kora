from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.admission_reasons import AdmissionReasons
from kora.db.graph_physical_queries import (
    NODE_STATUSES,
    OBSERVED_NODES,
    OPEN_WAITS,
    WAIT_KINDS,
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
from kora.db.known_run_queries import CURRENT_WAITS, EXPLAINED_WAITS, run_time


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


@dataclass(slots=True)
class RunWaits:
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(WAIT_KINDS, 0))
    recheck_at: datetime | None = None
    admission_reasons: dict[str, int] | None = None

    def record(self, kind: str, wake: object, unscheduled: bool, encoding: str) -> None:
        self.counts[kind] += 1
        if kind == "admission" and not unscheduled:
            moment = run_time(wake, encoding)
            if self.recheck_at is None or moment < self.recheck_at:
                self.recheck_at = moment


async def _current_waits(
    connection: AsyncConnection,
    waiting: dict[str, tuple[str, bool]],
    counts: Counter[str],
    waits: dict[str, RunWaits] | None,
    reasons: AdmissionReasons | None,
    budget: PhysicalReadBudget,
    encoding: str,
) -> None:
    seen: set[str] = set()
    source = OPEN_WAITS if waits is None else CURRENT_WAITS
    if reasons is not None:
        source = EXPLAINED_WAITS
    async for rows in read_batches(connection, source, list(waiting), budget, encoding):
        for node, _, value, *details in rows:
            if not isinstance(node, str) or node in seen or value is None:
                raise PhysicalWorkRejected()
            seen.add(node)
            run_id, top = waiting[node]
            if waits is None:
                admission = value == 1
            else:
                wake, unscheduled, *reason = details
                if not isinstance(value, str) or not isinstance(unscheduled, bool):
                    raise PhysicalWorkRejected()
                waits[run_id].record(value, wake, unscheduled, encoding)
                admission = value == "admission"
                if admission and reasons is not None:
                    reasons.record(reason[0], encoding)
            if top and admission:
                counts[run_id] += 1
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
    waits: dict[str, RunWaits] | None = None,
    reasons: AdmissionReasons | None = None,
) -> dict[str, RunActivity]:
    physical = dict.fromkeys(run_ids, False)
    admissions: Counter[str] = Counter()
    states = {key: dict.fromkeys(NODE_STATUSES, 0) for key in run_ids}
    async for rows in read_batches(
        connection, OBSERVED_NODES, list(run_ids), budget, encoding
    ):
        nodes: dict[str, str] = {}
        waiting: dict[str, tuple[str, bool]] = {}
        for run_id, node, (top, state) in node_rows(rows):
            nodes[node] = run_id
            if top is None:
                raise PhysicalWorkRejected()
            if top or waits is not None:
                if not isinstance(state, str):
                    raise PhysicalWorkRejected()
                if top:
                    states[run_id][state] += 1
                if state == "waiting":
                    waiting[node] = run_id, bool(top)
        del rows
        await _current_waits(
            connection, waiting, admissions, waits, reasons, budget, encoding
        )
        await read_attempts(connection, nodes, physical, budget, encoding, facts=facts)
    return {
        key: RunActivity(states[key], admissions[key], physical[key]) for key in run_ids
    }
