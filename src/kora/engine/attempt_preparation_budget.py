from dataclasses import dataclass

from kora.db.native_values import NAMESPACE_POLICY_NATIVE_LIMIT
from kora.engine.graph_execution_contract import (
    CheckedExecutionContract,
    ExecutionContractReadLimits,
    execution_contract_read_reservation,
)
from kora.engine.readiness import ReadinessInput
from kora.engine.start_records import MAX_PARAMS_BYTES
from kora.ir.cost import PriceRevision
from kora.ir.diagnostic_collection import MAX_DIAGNOSTIC_BYTES
from kora.ir.personal_dag import MAX_PORTS
from kora.protocols.worker_claim_wire import (
    MAX_IMMUTABLE_BYTES,
    MAX_NODE_POLICY_BYTES,
    MAX_POLICY_BYTES,
    ClaimWireRejected,
)


@dataclass(frozen=True, slots=True)
class AttemptPreparationLimits:
    graph: ExecutionContractReadLimits
    owned_units: int
    retained_units: int
    work_units: int

    def __post_init__(self) -> None:
        if (
            type(self.owned_units) is not int
            or self.owned_units < 0
            or any(
                type(value) is not int or value <= 0
                for value in (self.retained_units, self.work_units)
            )
        ):
            raise ClaimWireRejected()


@dataclass(frozen=True, slots=True)
class AttemptPreparationReservation:
    retained_units: int
    work_units: int


def _typed_units(width: int) -> int:
    return 292 * width + 45


def attempt_preparation_reservation(
    checked: CheckedExecutionContract,
    limits: AttemptPreparationLimits,
    inputs: tuple[ReadinessInput, ...] = (),
    *,
    reconstruct_params: bool = False,
) -> AttemptPreparationReservation:
    execution_contract_read_reservation(limits.graph)
    ir, contract = len(checked.canonical_ir), len(checked.canonical_contract)
    if (
        ir + contract > limits.graph.identity.max_encoded_bytes
        or ir > limits.graph.resources.logical.ir_bytes
    ):
        raise ClaimWireRejected()
    count = len(inputs)
    if count and 32 * (count + 1) ** 2 > limits.work_units:
        raise ClaimWireRejected()
    text_width = sum(len(entry.name) + len(entry.path or "") for entry in inputs)
    return _reservation(ir, contract, limits, count, text_width, reconstruct_params)


def installed_preparation_reservation(
    limits: AttemptPreparationLimits, *, personal_codex: bool, team_codex: bool = False
) -> AttemptPreparationReservation:
    execution_contract_read_reservation(limits.graph)
    canonical = limits.graph.identity.max_encoded_bytes
    ir = min(canonical, limits.graph.resources.logical.ir_bytes)
    count = MAX_PORTS if personal_codex else int(team_codex)
    return _reservation(
        ir, canonical, limits, count, (4160 if personal_codex else 64) * count, True
    )


def _reservation(
    ir: int,
    contract: int,
    limits: AttemptPreparationLimits,
    count: int,
    text_width: int,
    reconstruct_params: bool,
) -> AttemptPreparationReservation:
    input_work = 32 * (count + 1) ** 2 if count else 0
    namespace = NAMESPACE_POLICY_NATIVE_LIMIT
    node = MAX_NODE_POLICY_BYTES
    immutable = MAX_IMMUTABLE_BYTES
    policy = MAX_POLICY_BYTES
    params = MAX_PARAMS_BYTES
    price = PriceRevision.byte_limit
    logical_input, input_storage, source_wrapper = 2, 25, 37
    if count:
        logical_input = 2 + 128 * count + 6 * text_width
        input_storage = logical_input + 23 + 7 * count
        source_wrapper = 6 * input_storage + 8
    decodes = (ir, ir, contract, namespace, namespace, namespace, node, source_wrapper)
    renders = (
        namespace,
        ir,
        params,
        logical_input,
        price,
        immutable,
        node,
        namespace,
        node,
        policy,
        logical_input,
        input_storage,
        source_wrapper,
    )
    typed = (ir, namespace, namespace, node, node)
    auxiliaries = (
        ir + contract,
        params,
        price,
        namespace,
        source_wrapper,
        immutable + policy,
    ) + ((logical_input,) if count else ())
    encodings = (
        params,
        logical_input,
        price,
        immutable,
        node,
        namespace,
        node,
        policy,
        source_wrapper,
    )
    diagnostics = 2 * (_typed_units(MAX_DIAGNOSTIC_BYTES) + 36 * MAX_DIAGNOSTIC_BYTES)
    retained = (
        limits.owned_units
        + 12 * sum(decodes)
        + 36 * sum(renders)
        + sum(_typed_units(width) for width in typed)
        + 12 * sum(auxiliaries)
        + sum(encodings)
        + diagnostics
    )
    operations = (
        *decodes,
        *renders,
        *typed,
        *auxiliaries,
        *encodings,
        MAX_DIAGNOSTIC_BYTES,
        MAX_DIAGNOSTIC_BYTES,
        ir + 11,
    )
    work = input_work + sum(32 * (width + 1) ** 2 for width in operations)
    if reconstruct_params:
        retained += 512 + 60 * params
        work += 512 + 3 * 32 * (params + 1) ** 2
    return AttemptPreparationReservation(retained, work)


def admit_attempt_preparation(
    checked: CheckedExecutionContract,
    limits: AttemptPreparationLimits,
    inputs: tuple[ReadinessInput, ...] = (),
    *,
    reconstruct_params: bool = False,
) -> AttemptPreparationReservation:
    reservation = attempt_preparation_reservation(
        checked, limits, inputs, reconstruct_params=reconstruct_params
    )
    if (
        reservation.retained_units > limits.retained_units
        or reservation.work_units > limits.work_units
    ):
        raise ClaimWireRejected()
    return reservation
