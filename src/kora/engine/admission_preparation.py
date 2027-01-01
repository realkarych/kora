import asyncio
from dataclasses import dataclass
from datetime import datetime

from kora.db.claim_snapshot_reads import PRICE_NATIVE_BYTES
from kora.db.claim_source_values import decode_claim_source
from kora.db.connection import (
    SNAPSHOT_NATIVE_ERRORS,
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    require_snapshot_time,
)
from kora.db.dependency_reads import BodyIteration
from kora.db.native_values import NAMESPACE_POLICY_NATIVE_LIMIT
from kora.db.types import DIGEST_LENGTH
from kora.engine.admission_snapshot import (
    AcquiredAdmissionSnapshot,
    AdmissionCandidateUnavailable,
    AdmissionDependencies,
    AdmissionSnapshotLimits,
    PreparedGraphCache,
    PreparedGraphCacheEntry,
    SingleSlotRecheck,
    acquire_admission_snapshot,
)
from kora.engine.attempt_capacity import PreparedGraphCaps, prepare_graph_caps
from kora.engine.graph_execution_contract import (
    CheckedExecutionContract,
    check_detached_execution_contract,
    execution_contract_read_reservation,
)
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import AcquiredGraphSnapshot
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT
from kora.engine.namespace_policy import NamespacePolicyConfiguration
from kora.engine.readiness import (
    PreparedReadiness,
    ordinary_readiness,
    prepare_readiness,
)
from kora.engine.run_input_values import decode_run_input_value
from kora.ir.cost import PriceRevision
from kora.ir.diagnostic_collection import MAX_DIAGNOSTIC_BYTES
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import clear_exception_details, raise_safe

PREPARED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.admission_preparation.completed",
        COMPONENT,
        Level.DEBUG,
        "admission source preparation completed",
        {"prepared": FieldKind.BOOLEAN},
    )
)


class AdmissionPreparationRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("admission sources cannot be prepared")


class AdmissionPreparationUnavailable(AdmissionPreparationRejected):
    pass


@dataclass(frozen=True, slots=True)
class AdmissionPreparationLimits:
    snapshot: AdmissionSnapshotLimits
    retained_units: int
    work_units: int


@dataclass(frozen=True, slots=True)
class AdmissionPreparationReservation:
    retained_units: int
    work_units: int


@dataclass(frozen=True, slots=True, repr=False)
class PreparedAdmissionSnapshot:
    acquired: AcquiredAdmissionSnapshot
    checked: CheckedExecutionContract
    cap_checked: CheckedExecutionContract
    readiness: PreparedReadiness
    caps: PreparedGraphCaps
    price: PriceRevision
    policy: NamespacePolicyConfiguration
    reservation: AdmissionPreparationReservation


def _typed_units(width: int) -> int:
    return 292 * width + 45


def admission_preparation_reservation(
    limits: AdmissionPreparationLimits,
) -> AdmissionPreparationReservation:
    if any(
        type(value) is not int or value <= 0
        for value in (limits.retained_units, limits.work_units)
    ):
        raise AdmissionPreparationRejected()
    snapshot = limits.snapshot
    snapshot.admit()
    native, raw = snapshot.reservation()
    graph_retained, graph_work = execution_contract_read_reservation(snapshot.graph)
    ir = min(
        snapshot.graph.identity.max_encoded_bytes,
        snapshot.graph.resources.logical.ir_bytes,
    )
    namespace, params = NAMESPACE_POLICY_NATIVE_LIMIT, snapshot.inputs.params
    price = PRICE_NATIVE_BYTES + 6
    decodes = (ir, ir, params, price, namespace + 6, namespace, namespace, namespace)
    renders = (
        ir,
        ir,
        params,
        price,
        namespace + 6,
        namespace,
        namespace,
        namespace,
        namespace,
    )
    typed = (ir, ir, price)
    auxiliary = (
        ir,
        ir,
        params,
        price,
        price,
        namespace,
        namespace,
        2 * DIGEST_LENGTH,
        128,
    )
    diagnostic = MAX_DIAGNOSTIC_BYTES
    retained = (
        512
        + native
        + raw
        + 2 * graph_retained
        + 12 * sum(decodes)
        + 36 * sum(renders)
        + sum(_typed_units(width) for width in typed)
        + 12 * sum(auxiliary)
        + _typed_units(diagnostic)
        + 36 * diagnostic
    )
    work = (
        512
        + 2 * graph_work
        + sum(
            32 * (width + 1) ** 2
            for width in (
                *decodes,
                *renders,
                *typed,
                *auxiliary,
                diagnostic,
                diagnostic,
            )
        )
    )
    return AdmissionPreparationReservation(retained, work)


def checked_admission_graph(
    acquired: AcquiredGraphSnapshot, limits: AdmissionSnapshotLimits
) -> CheckedExecutionContract:
    graph = acquired.graph
    return check_detached_execution_contract(
        graph,
        GraphVersionPin(
            graph.graph_id, graph.id, graph.digests[1].decode(graph.encoding)
        ),
        GraphResourceScope(graph.namespace_id, graph.graph_id, graph.id),
        acquired.physical,
        acquired.owners,
        limits=limits.graph,
    )


def _prepare(
    acquired: AcquiredAdmissionSnapshot,
    limits: AdmissionPreparationLimits,
    reservation: AdmissionPreparationReservation,
    subgraphs: bool,
    body: BodyIteration | None,
    graph_cache: PreparedGraphCache | None = None,
) -> PreparedAdmissionSnapshot:
    maximum = limits.snapshot.graph.resources.logical.ir_bytes
    cached = (
        None
        if graph_cache is None or acquired.cap_graph is not acquired.graph
        else graph_cache.get(acquired.graph, limits.snapshot.graph, subgraphs, body)
    )
    if cached is not None:
        checked = cached.checked
        cap_checked = checked
        readiness = cached.readiness
        caps = cached.caps
    else:
        checked = checked_admission_graph(acquired.graph, limits.snapshot)
        cap_checked = (
            checked
            if acquired.cap_graph is acquired.graph
            else checked_admission_graph(acquired.cap_graph, limits.snapshot)
        )
        readiness = (
            ordinary_readiness(checked, maximum, body)
            if subgraphs
            else prepare_readiness(checked, max_ir_bytes=maximum)
        )
        caps = prepare_graph_caps(cap_checked, max_ir_bytes=maximum)
        if graph_cache is not None and acquired.cap_graph is acquired.graph:
            graph_cache.put(
                acquired.graph,
                limits.snapshot.graph,
                subgraphs,
                body,
                PreparedGraphCacheEntry(checked, readiness, caps),
            )
    decode_run_input_value(acquired.params, max_bytes=limits.snapshot.inputs.params)
    encoding = acquired.graph.physical.encoding
    policy = NamespacePolicyConfiguration.prepare(
        acquired.candidate.run.namespace_id,
        acquired.policy.revision,
        decode_claim_source(acquired.policy.payload, encoding),
    )
    price = PriceRevision.model_validate(
        {
            "id": acquired.price_table_id,
            "namespace_id": acquired.price.namespace_id,
            "effective_from": acquired.price.effective_from.decode(encoding),
            "version": 1,
            "normalization_version": 1,
            "prices": decode_claim_source(acquired.price.prices, encoding),
        }
    )
    return PreparedAdmissionSnapshot(
        acquired, checked, cap_checked, readiness, caps, price, policy, reservation
    )


async def prepare_admission_snapshot(
    database: Database,
    node_id: str,
    limits: AdmissionPreparationLimits,
    *,
    observed_at: datetime,
    periodic_recheck: bool,
    deadline: float,
    agent_only: bool = False,
    subgraphs: bool = False,
    body: BodyIteration | None = None,
    dependencies: AdmissionDependencies | None = None,
    graph_cache: PreparedGraphCache | None = None,
    single_slot: SingleSlotRecheck | None = None,
) -> PreparedAdmissionSnapshot:
    acquired: AcquiredAdmissionSnapshot | None = None
    prepared: PreparedAdmissionSnapshot | None = None
    completed = False
    try:
        reservation = admission_preparation_reservation(limits)
        if (
            reservation.retained_units > limits.retained_units
            or reservation.work_units > limits.work_units
        ):
            raise AdmissionPreparationRejected()
        acquired = await acquire_admission_snapshot(
            database,
            node_id,
            limits.snapshot,
            observed_at=observed_at,
            periodic_recheck=periodic_recheck,
            deadline=deadline,
            agent_only=agent_only,
            body=body,
            dependencies=dependencies,
            single_slot=single_slot,
        )
        prepared = _prepare(
            acquired,
            limits,
            reservation,
            subgraphs,
            body,
            graph_cache
            if graph_cache is not None
            else (None if dependencies is None else dependencies.graph_cache),
        )
        await asyncio.sleep(0)
        require_snapshot_time(deadline)
        if dependencies is not None and body is None:
            dependencies.record(acquired.candidate.run, prepared.readiness)
        completed = True
        return prepared
    except asyncio.CancelledError as error:
        clear_exception_details(error)
        raise
    except (
        ValueError,
        TypeError,
        RecursionError,
        OverflowError,
        DatabaseSnapshotRejected,
        *SNAPSHOT_NATIVE_ERRORS,
    ) as error:
        if (
            isinstance(error, AdmissionCandidateUnavailable)
            or (acquired is not None and isinstance(error, ValueError))
            or isinstance(error, DatabaseSnapshotRejected)
            and error.reason is DatabaseSnapshotFailure.DEADLINE
        ):
            raise_safe(AdmissionPreparationUnavailable())
        raise_safe(AdmissionPreparationRejected())
    finally:
        del acquired, prepared, database, node_id, limits
        diagnostics = current_diagnostics()
        if diagnostics is not None:
            diagnostics.logger(COMPONENT).emit(PREPARED, prepared=completed)
