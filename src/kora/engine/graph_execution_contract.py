from dataclasses import dataclass
from typing import Never, cast

from kora.db.graph_resource_owner_reads import AcquiredGraphResourceOwners
from kora.db.graph_value_json import GraphValueFailure, GraphValueRejected
from kora.db.graph_version_reads import AcquiredGraphVersion, transport_limit
from kora.db.types import DIGEST_LENGTH
from kora.engine.graph_parameter_evaluation import (
    parameter_preparation_reservation,
    parameter_source_budgets,
    prepare_graph_parameter_evaluation,
    read_parameter_profile,
)
from kora.engine.graph_projection_paths import (
    GraphProjectionReadLimits,
    ParameterProjectionPaths,
    read_graph_cel_projection_paths,
)
from kora.engine.graph_resource_references import (
    NATIVE_RESOURCE_ENCODINGS,
    GraphResourceOwnerEvidence,
    GraphResourceReferenceLimits,
    GraphResourceReferences,
    GraphResourceScope,
    NativeGraphResourceTransport,
    check_graph_resource_references,
)
from kora.engine.graph_version_identity import (
    GraphVersionIdentityLimits,
    GraphVersionPin,
    graph_version_read_hash_bytes,
    read_graph_version_identity,
)
from kora.engine.parameter_schema_references import (
    ParameterReferenceBudget,
    ParameterSchemaArena,
)
from kora.engine.parameter_schema_source import (
    ParameterSchemaSourceFailure,
    ParameterSchemaSourceRejected,
    build_parameter_schema_arena,
)
from kora.ir.json import JsonObject
from kora.ir.standard_parameter_preparation import PreparedStandardParameters
from kora.ir.standard_schema_policy import LIMITS as STANDARD_SCHEMA_LIMITS
from kora.ir.standard_schema_policy import SourceDecision
from kora.ir.structured_schema_work import PARAMETERS as SCHEMA_PREPARATION_LIMITS
from kora.observability.errors import clear_traceback, raise_safe

MEMBERS = (
    "semantics",
    "type_contracts",
    "parameters",
    "outputs",
    "retry_policies",
    "cel_expressions",
    "cel_projection_paths",
    "command_resources",
)
PARAMETER_MEMBERS = MEMBERS[:3] + ("parameter_evaluation",) + MEMBERS[3:]
NATIVE_TRANSPORT_COPIES = 4
CANONICAL_PAIR_COPIES = 4
DECIMAL_READ_WRITE_PASSES = 2
_CHECKED_EXECUTION_CONTRACT = object()


@dataclass(frozen=True, slots=True)
class ExecutionContractReadLimits:
    identity: GraphVersionIdentityLimits
    projection: GraphProjectionReadLimits
    resources: GraphResourceReferenceLimits
    physical_input_bytes: int
    max_retained_bytes: int
    max_work: int


@dataclass(frozen=True, slots=True)
class ParameterSchemaReadLimits:
    work: int
    payload_bytes: int
    entries: int
    max_container_depth: int
    max_integer_bits: int
    selection_work: int
    selection_payload_bytes: int
    selection_entries: int


class CheckedExecutionContract:
    __slots__ = (
        "_namespace_id",
        "_graph_id",
        "_version_id",
        "_execution_contract_digest",
        "canonical_ir",
        "canonical_contract",
        "resources",
        "parameter_paths",
        "parameter_schema",
        "parameter_evaluation",
    )
    _namespace_id: str
    _graph_id: str
    _version_id: str
    _execution_contract_digest: str
    canonical_ir: str
    canonical_contract: str
    resources: GraphResourceReferences
    parameter_paths: ParameterProjectionPaths
    parameter_schema: ParameterSchemaArena | None
    parameter_evaluation: PreparedStandardParameters | None

    def __init__(
        self,
        scope: GraphResourceScope,
        pin: GraphVersionPin,
        canonical_ir: str,
        canonical_contract: str,
        resources: GraphResourceReferences,
        parameter_paths: ParameterProjectionPaths,
        parameter_schema: ParameterSchemaArena | None = None,
        *,
        parameter_evaluation: PreparedStandardParameters | None = None,
        issuer: object = None,
    ) -> None:
        if hasattr(self, "_namespace_id"):
            del self, scope, pin, canonical_ir, canonical_contract, resources
            del parameter_paths, parameter_schema, parameter_evaluation, issuer
            raise AttributeError("checked execution contract is immutable")
        if issuer is not _CHECKED_EXECUTION_CONTRACT:
            del self, scope, pin, canonical_ir, canonical_contract, resources
            del parameter_paths, parameter_schema, parameter_evaluation, issuer
            raise TypeError("execution contract requires the complete checking reader")
        object.__setattr__(self, "_namespace_id", scope.namespace_id)
        object.__setattr__(self, "_graph_id", scope.graph_id)
        object.__setattr__(self, "_version_id", scope.version_id)
        object.__setattr__(
            self, "_execution_contract_digest", pin.execution_contract_digest
        )
        object.__setattr__(self, "canonical_ir", canonical_ir)
        object.__setattr__(self, "canonical_contract", canonical_contract)
        object.__setattr__(self, "resources", resources)
        object.__setattr__(self, "parameter_paths", parameter_paths)
        object.__setattr__(self, "parameter_schema", parameter_schema)
        object.__setattr__(self, "parameter_evaluation", parameter_evaluation)

    @property
    def scope(self) -> GraphResourceScope:
        return GraphResourceScope(self._namespace_id, self._graph_id, self._version_id)

    @property
    def pin(self) -> GraphVersionPin:
        return GraphVersionPin(
            self._graph_id, self._version_id, self._execution_contract_digest
        )

    def __setattr__(self, name: str, value: object) -> Never:
        raise AttributeError("checked execution contract is immutable")

    def __delattr__(self, name: str) -> Never:
        raise AttributeError("checked execution contract is immutable")

    def __getstate__(self) -> Never:
        raise TypeError("checked execution contract requires explicit access")


def structured_output_preparation_reservation(output_bytes: int) -> tuple[int, int]:
    preparations = output_bytes // DIGEST_LENGTH
    source = (
        SCHEMA_PREPARATION_LIMITS["max_input_bytes"]
        + SCHEMA_PREPARATION_LIMITS["max_input_nodes"]
    )
    scratch = (
        source
        + SCHEMA_PREPARATION_LIMITS["max_auxiliary_bytes"]
        + SCHEMA_PREPARATION_LIMITS["max_auxiliary_entries"]
    )
    limits = STANDARD_SCHEMA_LIMITS
    nodes, positions, edges, documents = (
        limits["max_schema_nodes"],
        limits["max_schema_positions"],
        limits["max_reference_edges"],
        limits["max_schema_documents"],
    )
    entries = (
        8 * nodes
        + 12 * positions
        + 12 * edges
        + 28 * documents
        + 256 * (limits["max_schema_depth"] + 1)
        + 2 * limits["max_schema_array_items"]
        + 64
    )
    variable = (
        13 * limits["max_schema_source_bytes"]
        + 32 * limits["max_schema_string_bytes"]
        + 128 * documents
        + 2 * limits["max_schema_integer_bits"]
    )
    work = 4 * (
        limits["max_validation_score"]
        + limits["max_schema_source_bytes"]
        + nodes
        + entries
    )
    return max(scratch, variable + entries), preparations * max(
        source + SCHEMA_PREPARATION_LIMITS["max_preparation_work"], work
    )


def execution_contract_read_reservation(
    limits: ExecutionContractReadLimits,
) -> tuple[int, int]:
    resources = limits.resources
    logical = resources.logical
    if any(
        type(value) is not int or value <= 0
        for value in (
            limits.physical_input_bytes,
            limits.max_retained_bytes,
            limits.max_work,
            resources.source_bytes,
            resources.scratch,
            resources.work,
            logical.ir_bytes,
            logical.scratch,
            logical.work,
        )
    ):
        raise GraphValueRejected(GraphValueFailure.BUDGET)
    pair = limits.identity.max_encoded_bytes
    native = transport_limit(pair, 2) + 6 * DIGEST_LENGTH
    pair_copies = NATIVE_TRANSPORT_COPIES * native + CANONICAL_PAIR_COPIES * pair
    projection = limits.projection
    cel = projection.cel
    preparation_scratch, preparation_work = structured_output_preparation_reservation(
        cel.output_context_bytes
    )
    parameter_scratch, parameter_work = parameter_preparation_reservation(
        cel.output_context_bytes
    )
    retained = (
        pair_copies
        + limits.physical_input_bytes
        + projection.source_bytes
        + projection.scratch_bytes
        + cel.typed_bytes
        + projection.section_bytes
        + logical.ir_bytes
        + logical.scratch
        + resources.source_bytes
        + resources.scratch
        + max(preparation_scratch, parameter_scratch)
    )
    max_token = max(
        pair,
        cel.output_context_bytes,
        cel.parameter_context_bytes,
        cel.comparison_bytes,
        projection.retry_bytes,
        projection.section_bytes,
    )
    decimal_work = DECIMAL_READ_WRITE_PASSES * (
        pair * pair + max_token * projection.source_bytes
    )
    work = (
        pair_copies
        + decimal_work
        + min(limits.identity.max_hash_bytes, graph_version_read_hash_bytes(pair))
        + projection.source_bytes
        + projection.work
        + cel.typed_work
        + projection.section_bytes
        + logical.work
        + resources.work
        + limits.physical_input_bytes
        + preparation_work
        + parameter_work
    )
    if retained > limits.max_retained_bytes or work > limits.max_work:
        raise GraphValueRejected(GraphValueFailure.BUDGET)
    return retained, work


def check_execution_contract_projection_members(
    canonical_ir: str, saved: JsonObject, limits: ExecutionContractReadLimits
) -> ParameterProjectionPaths:
    if tuple(saved) not in (MEMBERS, PARAMETER_MEMBERS):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    if tuple(saved) == PARAMETER_MEMBERS:
        read_parameter_profile(saved["parameter_evaluation"])
    return read_graph_cel_projection_paths(
        canonical_ir, saved, limits=limits.projection
    ).parameters


def check_execution_contract_members(
    canonical_ir: str,
    saved: JsonObject,
    physical: object,
    scope: GraphResourceScope,
    owners: GraphResourceOwnerEvidence,
    limits: ExecutionContractReadLimits,
) -> tuple[GraphResourceReferences, ParameterProjectionPaths]:
    paths = check_execution_contract_projection_members(canonical_ir, saved, limits)
    try:
        resources = check_graph_resource_references(
            canonical_ir,
            saved["command_resources"],
            physical,
            scope,
            owners,
            limits=limits.resources,
        )
        return resources, paths
    finally:
        del paths


def _prepare_parameter_schema(
    saved: JsonObject, limits: ParameterSchemaReadLimits
) -> ParameterSchemaArena:
    if type(limits) is not ParameterSchemaReadLimits:
        raise GraphValueRejected(GraphValueFailure.BUDGET)
    parameters = cast(JsonObject, saved["parameters"])
    return build_parameter_schema_arena(
        parameters["schema"],
        saved["type_contracts"],
        budget=ParameterReferenceBudget(
            limits.work, limits.payload_bytes, limits.entries
        ),
        max_container_depth=limits.max_container_depth,
        max_integer_bits=limits.max_integer_bits,
        selection_budget=ParameterReferenceBudget(
            limits.selection_work,
            limits.selection_payload_bytes,
            limits.selection_entries,
        ),
    )


def _prepare_parameter_evaluation(
    saved: JsonObject, limits: ExecutionContractReadLimits
) -> PreparedStandardParameters | None:
    if tuple(saved) == MEMBERS:
        return None
    source, selection = parameter_source_budgets(
        limits.projection.cel.output_context_bytes
    )
    prepared = prepare_graph_parameter_evaluation(
        cast(JsonObject, saved["parameters"]),
        cast(list[JsonObject], saved["type_contracts"]),
        saved["parameter_evaluation"],
        source_budget=source,
        selection_budget=selection,
    )
    if isinstance(prepared, SourceDecision):
        raise GraphValueRejected(
            GraphValueFailure.BUDGET
            if prepared.reason == "evaluation_exhausted"
            else GraphValueFailure.VERSION
        )
    return prepared


def _checked_result(
    acquired: AcquiredGraphVersion,
    pin: GraphVersionPin,
    scope: GraphResourceScope,
    physical: object,
    owners: GraphResourceOwnerEvidence,
    limits: ExecutionContractReadLimits,
    parameter_schema_limits: ParameterSchemaReadLimits | None,
) -> CheckedExecutionContract | GraphValueFailure:
    try:
        execution_contract_read_reservation(limits)
        if (
            type(acquired) is not AcquiredGraphVersion
            or type(scope) is not GraphResourceScope
            or type(pin) is not GraphVersionPin
            or type(pin.graph_id) is not str
            or type(pin.version_id) is not str
            or type(pin.execution_contract_digest) is not str
        ):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        if type(owners) is AcquiredGraphResourceOwners:
            if type(physical) is not NativeGraphResourceTransport or any(
                type(value) is not str
                for value in (
                    acquired.namespace_id,
                    acquired.graph_id,
                    acquired.id,
                    acquired.encoding,
                    scope.namespace_id,
                    scope.graph_id,
                    scope.version_id,
                    physical.encoding,
                )
            ):
                raise GraphValueRejected(GraphValueFailure.INVALID)
            encoding = "utf-8" if acquired.encoding == "ascii" else acquired.encoding
            if (
                physical.encoding not in NATIVE_RESOURCE_ENCODINGS
                or physical.encoding != encoding
            ):
                raise GraphValueRejected(GraphValueFailure.INVALID)
        if (
            acquired.namespace_id != scope.namespace_id
            or scope.graph_id != pin.graph_id
            or scope.version_id != pin.version_id
        ):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        identity = read_graph_version_identity(acquired, pin, limits=limits.identity)
        saved = identity.values.execution_contract
        resources, paths = check_execution_contract_members(
            identity.canonical_ir,
            saved,
            physical,
            scope,
            owners,
            limits,
        )
        parameter_schema = (
            None
            if parameter_schema_limits is None
            else _prepare_parameter_schema(saved, parameter_schema_limits)
        )
        return CheckedExecutionContract(
            scope,
            pin,
            identity.canonical_ir,
            identity.canonical_contract,
            resources,
            paths,
            parameter_schema,
            parameter_evaluation=_prepare_parameter_evaluation(saved, limits),
            issuer=_CHECKED_EXECUTION_CONTRACT,
        )
    except GraphValueRejected as rejected:
        clear_traceback(rejected)
        return rejected.reason
    except ParameterSchemaSourceRejected as rejected:
        clear_traceback(rejected)
        return (
            GraphValueFailure.BUDGET
            if rejected.reason is ParameterSchemaSourceFailure.CAPACITY
            else GraphValueFailure.INVALID
        )


def check_detached_execution_contract(
    acquired: AcquiredGraphVersion,
    pin: GraphVersionPin,
    scope: GraphResourceScope,
    physical: object,
    owners: GraphResourceOwnerEvidence,
    *,
    limits: ExecutionContractReadLimits,
    parameter_schema_limits: ParameterSchemaReadLimits | None = None,
) -> CheckedExecutionContract:
    result = _checked_result(
        acquired, pin, scope, physical, owners, limits, parameter_schema_limits
    )
    if isinstance(result, CheckedExecutionContract):
        return result
    del acquired, pin, scope, physical, owners, parameter_schema_limits
    raise_safe(GraphValueRejected(result))
