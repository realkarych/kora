from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncConnection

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
from kora.db.graph_run_observation import RunActivity, read_checked_run_activity
from kora.db.identifiers import is_identifier
from kora.db.known_run_queries import known_run_row
from kora.db.tables import OUTSTANDING_RUN_STATUSES

RUN_STATUSES = (*OUTSTANDING_RUN_STATUSES, "succeeded", "failed", "cancelled")


@dataclass(frozen=True, slots=True)
class KnownRunObservation:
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


def _text(value: object, encoding: str) -> str:
    if isinstance(value, bytes):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            value = None
    if isinstance(value, str):
        return value
    raise PhysicalWorkRejected()


def _time(value: object, encoding: str) -> datetime:
    if isinstance(value, datetime):
        return value
    raw = _text(value, encoding)
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        moment = None
    if (
        moment is None
        or not raw.endswith("+00:00")
        or moment.isoformat(timespec="microseconds") != raw
    ):
        raise PhysicalWorkRejected()
    return moment


async def read_known_run_observation(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    budget: PhysicalReadBudget,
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
    graph_id = _text(graph, encoding)
    version_id = _text(version, encoding)
    graph_name = _text(name, encoding)
    status = _text(state, encoding)
    if (
        not is_identifier(graph_id)
        or not is_identifier(version_id)
        or GRAPH_NAME_PATTERN.fullmatch(graph_name) is None
        or status not in RUN_STATUSES
        or not isinstance(number, int)
        or number < 1
    ):
        raise PhysicalWorkRejected()
    created_at = _time(created, encoding)
    started_at = None if unstarted else _time(start, encoding)
    finished_at = None if unfinished else _time(finish, encoding)
    target_held_since = None if unheld else _time(held, encoding)
    facts = RunAttemptFacts()
    activity = await read_checked_run_activity(
        connection, (run_id,), budget, encoding, facts={run_id: facts}
    )
    check_budget(budget)
    return KnownRunObservation(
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
        target_held_since,
        facts.execution_reserved,
        facts.recovery(),
    )
