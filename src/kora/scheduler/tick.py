import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from kora.db.deadline_discovery import DueAttemptSweep
from kora.db.identifiers import Clock
from kora.db.pending_runs import RunStatusSweep
from kora.db.reads import MarkedRunSweep
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.admission_snapshot import AdmissionDependencies
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.pending_promotion import PendingPromotion
from kora.engine.run_promotion import PromotionOutcome
from kora.engine.staging_maintenance import StagingMaintenance
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.protocols.scheduler_lifecycle import SchedulerFailure
from kora.scheduler.discovery import Discovery
from kora.scheduler.pending_head import PendingHeadObserver
from kora.scheduler.subgraphs import SubgraphScheduler

COMPONENT: str = CATALOG.register_component("scheduler")
LIFECYCLE = CATALOG.register(
    EventSpec(
        "scheduler.lifecycle",
        COMPONENT,
        Level.INFO,
        "scheduler lifecycle",
        {"outcome": FieldKind.STRING},
    )
)
TRANSITION = CATALOG.register(
    EventSpec(
        "scheduler.transition",
        COMPONENT,
        Level.DEBUG,
        "scheduler transition committed",
        {"outcome": FieldKind.STRING},
    )
)


def emit(event: EventSpec, outcome: str) -> None:
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(event, outcome=outcome)


@dataclass(frozen=True)
class Tick:
    discovery: Discovery
    clock: Clock
    read_seconds: float
    promotion: PendingPromotion
    admission: AdmissionProcessor
    maintenance: StagingMaintenance
    pending_heads: PendingHeadObserver | None = None
    subgraphs: SubgraphScheduler | None = None

    def deadline(self) -> float:
        return asyncio.get_running_loop().time() + self.read_seconds

    async def attempt_page(
        self,
        sweep: DueAttemptSweep,
        stopped: Callable[[], bool],
        *,
        startup: bool = False,
    ) -> tuple[int, bool] | None:
        page = await self.discovery.read(
            partial(sweep.next_page, now=self.clock()), self.deadline()
        )
        if page is None:
            return None
        changed = False
        for attempt_id, run_id in page:
            if stopped():
                break
            changed |= await self.maintenance.attempt(
                attempt_id,
                run_id,
                lease=sweep.kind == "lease",
                startup=startup,
                deadline=self.deadline(),
                stopped=stopped,
            )
        return len(page), changed

    async def recover(self, stopped: Callable[[], bool]) -> None:
        sweep = DueAttemptSweep("lease", self.discovery.size)
        while not stopped():
            page = await self.attempt_page(sweep, stopped, startup=True)
            if page is None:
                raise SchedulerFailure()
            if page[0] < self.discovery.size:
                if not stopped():
                    emit(LIFECYCLE, "recovered")
                return
            await asyncio.sleep(0)

    async def run_page(
        self,
        sweep: RunStatusSweep | MarkedRunSweep,
        stopped: Callable[[], bool],
        dependencies: AdmissionDependencies | None,
    ) -> bool:
        page = await self.discovery.read(sweep.next_page, self.deadline())
        if page is None:
            return False
        changed = False
        for run_id in page.run_ids:
            if stopped():
                break
            deadline = self.deadline()
            if sweep is self.discovery.pending:
                outcome = await self.promotion.process(
                    run_id, deadline=deadline, stopped=stopped
                )
                if outcome is PromotionOutcome.APPLIED:
                    emit(TRANSITION, "promoted")
                    changed = True
            elif sweep is self.discovery.running:
                if self.subgraphs is not None:
                    changed |= await self.subgraphs.process(
                        run_id,
                        deadline=deadline,
                        stopped=stopped,
                        dependencies=dependencies,
                    )
                    deadline = self.deadline()
                changed |= await self.maintenance.expire_running(
                    run_id, deadline=deadline, stopped=stopped
                )
            else:
                if self.subgraphs is not None:
                    changed |= await self.subgraphs.process(
                        run_id, deadline=deadline, stopped=stopped, terminal=True
                    )
                    deadline = self.deadline()
                changed |= await self.maintenance.settle_marked(
                    run_id, deadline=deadline, stopped=stopped
                )
        return changed

    async def admit_page(
        self,
        stopped: Callable[[], bool],
        dependencies: AdmissionDependencies | None = None,
    ) -> bool:
        page = await self.discovery.read(
            self.discovery.admission.next_page, self.deadline()
        )
        if page is None:
            return False
        changed = False
        if dependencies is None and self.subgraphs is not None:
            dependencies = AdmissionDependencies()
        for node_id in page.node_ids:
            if stopped():
                break
            outcome = await self.admission.process(
                node_id,
                periodic_recheck=True,
                discovery=self.subgraphs is not None,
                dependencies=dependencies,
                deadline=self.deadline(),
                stopped=stopped,
            )
            if outcome is AttemptAdmissionState.QUEUED:
                emit(TRANSITION, "admitted")
                changed = True
            changed |= outcome is AttemptAdmissionState.EXPIRED
        return changed or page.ceiling is not None

    async def pending_head_page(self, stopped: Callable[[], bool]) -> bool:
        observer = self.pending_heads
        if observer is None or stopped():
            return False
        page = await self.discovery.read(
            self.discovery.pending_heads.next_page, self.deadline()
        )
        if page is None:
            return False
        result = await observer.process_page(page, stopped)
        if result.deferred:
            self.discovery.pending_heads.rewind_to(
                result.rewind_cursor, result.rewind_ceiling
            )
        if result.changed:
            emit(TRANSITION, "invalidated")
        return result.changed

    async def __call__(self, stopped: Callable[[], bool]) -> bool:
        changed = False
        for sweep in (self.discovery.leases, self.discovery.deadlines):
            if stopped():
                return changed
            page = await self.attempt_page(sweep, stopped)
            if page is not None:
                changed |= page[1]
            await asyncio.sleep(0)
        if stopped():
            return changed
        changed |= await self.pending_head_page(stopped)
        await asyncio.sleep(0)
        dependencies = AdmissionDependencies() if self.subgraphs is not None else None
        for sweep in (
            self.discovery.running,
            self.discovery.marked,
            self.discovery.pending,
        ):
            if stopped():
                return changed
            changed |= await self.run_page(sweep, stopped, dependencies)
            await asyncio.sleep(0)
        if stopped():
            return changed
        return await self.admit_page(stopped, dependencies) or changed
