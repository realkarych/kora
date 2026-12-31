import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy.exc import SQLAlchemyError

from kora.db.grant_history import HistoryReadLimits
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.graph_snapshot import GraphSnapshotLimits
from kora.engine.pending_promotion import PendingPromotion
from kora.engine.staging_maintenance import StagingMaintenance
from kora.engine.team_execution import TeamExecution
from kora.observability.errors import raise_safe
from kora.protocols.scheduler_lifecycle import SchedulerFailure
from kora.scheduler.discovery import Discovery
from kora.scheduler.pending_head import PendingHeadObserver
from kora.scheduler.subgraphs import SubgraphScheduler
from kora.scheduler.tick import LIFECYCLE, Tick, emit


class Scheduler:
    def __init__(self, tick: Tick) -> None:
        self._tick = tick
        self.triggers: Callable[[], Awaitable[bool]] | None = None
        self.on_change: Callable[[], None] | None = None
        self._stopped = asyncio.Event()
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stopped.set()
        self._wake.set()

    async def recover(self) -> None:
        try:
            await self._tick.recover(self._stopped.is_set)
        except (RuntimeError, SQLAlchemyError):
            raise_safe(SchedulerFailure())

    async def run(self) -> None:
        if self._stopped.is_set():
            return
        emit(LIFECYCLE, "started")
        try:
            while not self._stopped.is_set():
                self._wake.clear()
                fired = self.triggers is not None and await self.triggers()
                if await self._tick(self._stopped.is_set) or fired:
                    if self.on_change is not None:
                        self.on_change()
                    continue
                if self._stopped.is_set() or self._wake.is_set():
                    continue
                try:
                    async with asyncio.timeout(1.0):
                        await self._wake.wait()
                except TimeoutError:
                    continue
        except (RuntimeError, SQLAlchemyError):
            raise_safe(SchedulerFailure())
        finally:
            emit(LIFECYCLE, "stopped")


def first_claim_scheduler(
    admission: AdmissionProcessor,
    *,
    read_seconds: float = 10.0,
    page_size: int = 100,
    team: TeamExecution | None = None,
    pending_heads: PendingHeadObserver | None = None,
) -> Scheduler:
    if not admission.installed or admission.global_limit != 1:
        raise ValueError("first-Claim scheduling requires single-slot admission")
    return bounded_claim_scheduler(
        admission,
        read_seconds=read_seconds,
        page_size=page_size,
        team=team,
        pending_heads=pending_heads,
    )


def bounded_claim_scheduler(
    admission: AdmissionProcessor,
    *,
    read_seconds: float = 10.0,
    page_size: int = 100,
    team: TeamExecution | None = None,
    pending_heads: PendingHeadObserver | None = None,
    read_output: Callable[[str], Awaitable[bytes]] | None = None,
    closure_limits: tuple[HistoryReadLimits, int] | None = None,
) -> Scheduler:
    capacity = admission.global_limit
    if (
        not admission.installed
        or type(capacity) is not int
        or capacity <= 0
        or (capacity != 1 and (team is not None or admission.installation.team_agent))
    ):
        raise ValueError("a bounded admission profile is required")
    subgraphs = None
    if read_output is not None:
        if (
            not admission.installation.supports_dag
            or admission.installation.team_agent != (team is not None)
            or (team is not None and not team.local_team)
        ):
            raise ValueError(
                "installed subgraphs require a compatible local installation"
            )
        subgraphs = SubgraphScheduler(admission, read_output, closure_limits)
    return Scheduler(
        _claim_tick(admission, read_seconds, page_size, team, subgraphs, pending_heads)
    )


def subgraph_tick(
    admission: AdmissionProcessor,
    read_output: Callable[[str], Awaitable[bytes]],
    *,
    read_seconds: float = 10.0,
    page_size: int = 100,
    pending_heads: PendingHeadObserver | None = None,
) -> Tick:
    if admission.installed or admission.installation.team_agent:
        raise ValueError("subgraph scheduling requires ordinary admission")
    return _claim_tick(
        admission,
        read_seconds,
        page_size,
        None,
        SubgraphScheduler(admission, read_output),
        pending_heads,
    )


def _claim_tick(
    admission: AdmissionProcessor,
    read_seconds: float,
    page_size: int,
    team: TeamExecution | None,
    subgraphs: SubgraphScheduler | None,
    pending_heads: PendingHeadObserver | None = None,
) -> Tick:
    database, limits = admission.database, admission.limits
    clock, identifiers = admission.clock, admission.identifiers
    source = limits.preparation.snapshot
    source.admit()
    graph = GraphSnapshotLimits(
        source.graph, source.graph_native_bytes, source.owner_text_bytes
    )
    return Tick(
        Discovery(database, page_size),
        clock,
        read_seconds,
        PendingPromotion(
            database,
            graph,
            limits.promotion,
            clock,
            identifiers,
            personal_codex=admission.installation.personal,
            personal_harnesses=admission.installation.personal_harnesses,
            repository_grants=admission.installation.repository_grants,
            checked_reviews=admission.installation.recorded_codex,
            team_agent=admission.installation.team_agent,
            local_team=admission.installation.local_team,
            harness=admission.installation.harness,
            runtime_name=admission.installation.runtime_name,
        ),
        admission,
        StagingMaintenance(
            database,
            limits.promotion,
            limits.sources.attempt_row,
            clock,
            identifiers,
            admission.selection.runtime,
            personal_codex=admission.installation.personal,
            personal_harnesses=admission.installation.personal_harnesses,
            repository_grants=admission.installation.repository_grants,
            checked_reviews=admission.installation.recorded_codex,
            team_agent=admission.installation.team_agent,
            harness=admission.installation.harness,
            runtime_name=admission.installation.runtime_name,
            team=team if admission.installation.team_agent else None,
            sources=limits.sources,
        ),
        pending_heads=pending_heads,
        subgraphs=subgraphs,
    )
