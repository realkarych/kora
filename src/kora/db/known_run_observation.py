from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.admission_reasons import AdmissionReasons
from kora.db.attempt_capacity import RECOVERY_SAMPLE_SIZE, RunRecovery
from kora.db.graph_physical_work import (
    OWNER_ROWS,
    PhysicalReadBudget,
    PhysicalWorkLimit,
    PhysicalWorkRejected,
    RunAttemptFacts,
    check_budget,
    read_encoding,
)
from kora.db.graph_preparation_reads import GRAPH_NAME_PATTERN
from kora.db.graph_run_observation import (
    RunActivity,
    RunWaits,
    read_checked_run_activity,
)
from kora.db.identifiers import is_identifier
from kora.db.known_run_queries import RUN_STATUSES, known_run_row, run_text, run_time
from kora.db.run_scope_usage import read_checked_scope_usage
from kora.db.tables import OUTSTANDING_RUN_STATUSES


@dataclass(frozen=True, slots=True)
class KnownRunObservation:
    namespace_id: str
    run_id: str
    graph_id: str
    graph_name: str
    version_id: str
    version_number: int
    status: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    activity: RunActivity
    waits: RunWaits
    target_held_since: datetime | None
    execution_reserved: bool
    recovery: RunRecovery

    @property
    def outstanding(self) -> bool:
        return (
            self.status in OUTSTANDING_RUN_STATUSES
            or self.execution_reserved
            or self.target_held_since is not None
        )

    @property
    def recovery_truncated(self) -> bool:
        return self.recovery.count > RECOVERY_SAMPLE_SIZE


async def read_known_run_observation(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    budget: PhysicalReadBudget,
    *,
    include_admission_reasons: bool = False,
) -> KnownRunObservation | None:
    check_budget(budget)
    if not is_identifier(namespace_id) or not is_identifier(run_id):
        raise PhysicalWorkRejected()
    if budget.remaining < OWNER_ROWS:
        raise PhysicalWorkLimit()
    budget.remaining -= OWNER_ROWS
    row = await known_run_row(connection, namespace_id, run_id)
    check_budget(budget)
    if row is None:
        return None
    encoding = await read_encoding(connection)
    (
        graph,
        version,
        state,
        created,
        start,
        unstarted,
        finish,
        unfinished,
        name,
        number,
        held,
        unheld,
    ) = row
    graph_id = run_text(graph, encoding)
    version_id = run_text(version, encoding)
    graph_name = run_text(name, encoding)
    status = run_text(state, encoding)
    if (
        not is_identifier(graph_id)
        or not is_identifier(version_id)
        or GRAPH_NAME_PATTERN.fullmatch(graph_name) is None
        or status not in RUN_STATUSES
        or not isinstance(number, int)
        or number < 1
    ):
        raise PhysicalWorkRejected()
    created_at = run_time(created, encoding)
    started_at = None if unstarted else run_time(start, encoding)
    finished_at = None if unfinished else run_time(finish, encoding)
    target_held_since = None if unheld else run_time(held, encoding)
    facts = RunAttemptFacts()
    waits = RunWaits()
    reasons = (
        AdmissionReasons(namespace_id, graph_id) if include_admission_reasons else None
    )
    activity = await read_checked_run_activity(
        connection,
        (run_id,),
        budget,
        encoding,
        facts={run_id: facts},
        waits={run_id: waits},
        reasons=reasons,
    )
    if reasons is not None:
        waits.admission_reasons = reasons.counts
    check_budget(budget)
    return KnownRunObservation(
        namespace_id,
        run_id,
        graph_id,
        graph_name,
        version_id,
        number,
        status,
        created_at,
        started_at,
        finished_at,
        activity[run_id],
        waits,
        target_held_since,
        facts.execution_reserved,
        facts.recovery(),
    )


@dataclass(frozen=True, slots=True)
class KnownRunUsage:
    observation: KnownRunObservation
    namespace_outstanding_used: int
    graph_execution_runs_used: int


async def read_known_run_usage(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    budget: PhysicalReadBudget,
    *,
    include_admission_reasons: bool = False,
) -> KnownRunUsage | None:
    saved = await read_known_run_observation(
        connection,
        namespace_id,
        run_id,
        budget,
        include_admission_reasons=include_admission_reasons,
    )
    if saved is None:
        return None
    usage = await read_checked_scope_usage(connection, (saved,), budget)
    return KnownRunUsage(
        saved,
        usage.namespace_outstanding_used,
        usage.graph_execution_runs_used[saved.graph_id],
    )
