import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import (
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    DatabaseWriterFailure,
    DatabaseWriterRejected,
    require_snapshot_time,
)
from kora.db.grant_history import HistoryReadLimits
from kora.db.graph_value_json import GraphValueRejected
from kora.db.identifiers import is_identifier
from kora.db.run_input_reads import (
    RunInputBinding,
    RunInputField,
    acquire_run_input_on_connection,
)
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.admission_snapshot import AdmissionDependencies
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.claim_context import claim_parent
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import GraphSnapshotLimits, acquire_graph_snapshot
from kora.engine.locks import ScopeDeadlineExpired, TransitionLocks
from kora.engine.readiness import ReadinessRejected
from kora.engine.run_input_values import RunInputValueRejected
from kora.engine.run_settlement import RunSettlementFailed, held_target_scope
from kora.engine.subgraphs import (
    SubgraphPlan,
    Work,
    advance_subgraphs,
    has_subgraph_wrapper,
)
from kora.ir.deployment_checks import installation_findings


@dataclass(frozen=True, slots=True)
class SubgraphScheduler:
    admission: AdmissionProcessor
    read_output: Callable[[str], Awaitable[bytes]]
    closure_limits: tuple[HistoryReadLimits, int] | None = None

    async def prepare(
        self,
        run_id: str,
        deadline: float,
        *,
        terminal: bool = False,
        dependencies: AdmissionDependencies | None = None,
    ) -> SubgraphPlan | None:
        limits = self.admission.limits.preparation.snapshot
        limits.admit()
        async with self.admission.database.read_snapshot(deadline=deadline) as reader:
            if (
                self.admission.installation.supports_dag
                and not await has_subgraph_wrapper(reader, run_id)
            ):
                return None
            parent = await claim_parent(reader, run_id, limits.inputs.parent)
            if parent is None or (
                parent.status not in ("succeeded", "failed", "cancelled")
                if terminal
                else parent.status != "running"
            ):
                return None
            scope = GraphResourceScope(
                parent.namespace_id, parent.graph_id, parent.graph_version_id
            )
            binding = RunInputBinding(
                scope.namespace_id, scope.graph_id, scope.version_id, run_id
            )
            snapshot = await acquire_graph_snapshot(
                reader,
                scope,
                GraphSnapshotLimits(
                    limits.graph, limits.graph_native_bytes, limits.owner_text_bytes
                ),
            )
            raw = await acquire_run_input_on_connection(
                reader, binding, RunInputField.PARAMS, limits.inputs
            )
        if raw is None:
            return None
        plan = SubgraphPlan.prepare(
            run_id,
            snapshot,
            limits,
            raw,
            self.closure_limits,
            local_team=self.admission.installation.local_team,
        )
        if not installation_findings(plan.document, self.admission.installation).valid:
            return None
        if dependencies is not None:
            dependencies.record(binding, plan.root)
        return plan

    async def apply(
        self,
        run_id: str,
        plan: SubgraphPlan,
        deadline: float,
        stopped: Callable[[], bool],
        payload: tuple[str, bytes] | None = None,
        *,
        cancel: bool = False,
    ) -> Work:
        owner = self.admission
        if (
            plan.run_id != run_id
            or owner.initial_root_only
            or (owner.installation.team_agent and not owner.installation.local_team)
            or owner.installation.supports_dag
            != any(node.personal_dag for node in plan.root.nodes)
            or not installation_findings(plan.document, owner.installation).valid
        ):
            return Work()
        async with owner.database.transaction(admission_deadline=deadline) as writer:
            locks = TransitionLocks(writer)
            if stopped() or not await locks.acquire_run(run_id, wait=False):
                return Work()
            context = ExpiryContext(
                writer,
                locks,
                plan.checked.scope,
                run_id,
                owner.clock,
                owner.identifiers,
                owner.limits.promotion,
                owner.limits.sources.attempt_row,
            )
            target = await held_target_scope(context)
            scopes = context.capacity_scopes(owner.selection.runtime)
            if target is not None:
                scopes += (target,)
            await locks.acquire_scopes(scopes, deadline=deadline)
            require_snapshot_time(deadline)
            if stopped():
                return Work()
            return await advance_subgraphs(context, plan, payload, cancel=cancel)

    async def process(
        self,
        run_id: str,
        *,
        deadline: float,
        stopped: Callable[[], bool],
        cancel: bool = False,
        terminal: bool = False,
        dependencies: AdmissionDependencies | None = None,
    ) -> bool:
        if (
            stopped()
            or not is_identifier(run_id)
            or self.admission.initial_root_only
            or (
                self.admission.installation.team_agent
                and not self.admission.installation.local_team
            )
        ):
            return False
        timer = asyncio.timeout_at(deadline)
        try:
            async with timer:
                plan = await self.prepare(
                    run_id, deadline, terminal=terminal, dependencies=dependencies
                )
                if plan is None or stopped():
                    return False
                work = await self.apply(run_id, plan, deadline, stopped, cancel=cancel)
                if work.output is not None and not stopped():
                    payload = await self.read_output(work.output)
                    work = await self.apply(
                        run_id, plan, deadline, stopped, (work.output, payload)
                    )
                changed = work.changed
                for identity, body in work.candidates:
                    if stopped():
                        break
                    result = await self.admission.process(
                        identity,
                        periodic_recheck=True,
                        deadline=deadline,
                        stopped=stopped,
                        subgraphs=True,
                        body=body,
                    )
                    changed |= result in (
                        AttemptAdmissionState.QUEUED,
                        AttemptAdmissionState.EXPIRED,
                    )
                return changed
        except TimeoutError:
            if not timer.expired():
                raise
        except DatabaseSnapshotRejected as error:
            if error.reason is not DatabaseSnapshotFailure.DEADLINE:
                raise
        except DatabaseWriterRejected as error:
            if error.reason is not DatabaseWriterFailure.DEADLINE:
                raise
        except (
            ReadinessRejected,
            GraphValueRejected,
            ClaimSourcesRejected,
            RunInputValueRejected,
            ScopeDeadlineExpired,
            RunSettlementFailed,
        ):
            return False
        return False
