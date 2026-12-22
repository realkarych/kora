from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import select, update

from kora.cel_eval.binding import BindingUnavailable
from kora.cel_eval.errors import (
    ErrorContext,
    ErrorKind,
    EvaluationError,
    EvaluatorUnavailable,
)
from kora.cel_eval.evaluate import ResultType
from kora.cel_eval.thread import Evaluator
from kora.db.tables import artifact_version, node_instance
from kora.db.types import normalise_timestamp
from kora.engine.attempt_publication import published_input
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_cel_facts import checked_saved_facts
from kora.engine.graph_projection_paths import GraphProjectionReadLimits
from kora.engine.graph_version_identity import CheckedGraphVersionIdentity
from kora.engine.locks import COMPONENT
from kora.ir.approval_inputs import InputFailure
from kora.ir.cel_inventory_admission import (
    CheckedInventoryAdmission,
    InventoryAdmissionExhausted,
)
from kora.ir.document import GraphDocument
from kora.ir.expression_contexts import InputParameterContexts
from kora.ir.expression_fields import CheckedCelSite
from kora.ir.feedback import report_branch
from kora.ir.graph_projection_paths import (
    ProjectionAdmission,
    ProjectionRejected,
    cut_parameter_value,
    prepare_parameter_cut_paths,
)
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass, EventReason, ExecutionFailureReason
from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output_json,
)
from kora.ir.topology import BranchNode, GraphBody
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics

FAILED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.branch.failed",
        COMPONENT,
        Level.WARNING,
        "branch condition evaluation failed",
        {"field": FieldKind.STRING, "reason": FieldKind.STRING},
    )
)


@dataclass(frozen=True, slots=True, repr=False)
class BranchInputs:
    summary: bytes
    params: JsonObject


@dataclass(frozen=True, slots=True)
class BranchFailure:
    reason: EventReason


async def select_branch(
    context: ExpiryContext,
    version: CheckedGraphVersionIdentity,
    limits: GraphProjectionReadLimits,
    inputs: BranchInputs,
    agent_attempt: str,
    owner_id: str,
) -> str | BranchFailure:
    context.locks.require_connection(context.connection)
    context.require_capacity()
    if (
        version.pin.graph_id != context.scope.graph_id
        or version.pin.version_id != context.scope.version_id
    ):
        raise ValueError("invalid branch version")
    _, document, sites = checked_saved_facts(
        version.canonical_ir, version.values.execution_contract, limits.cel
    )
    graph = document.graph
    route = report_branch(graph)
    if (
        route is None
        or len(sites) != 1
        or sites[0].path
        != ("graph", "nodes", route.owner, "config", "cases", 0, "when")
    ):
        raise ValueError("invalid branch site")
    source = await published_input(
        context.connection,
        context.run_id,
        route.agent,
        "agent",
        "summary",
        "StructuredOutput",
    )
    if source is None:
        raise ValueError("missing published input")
    artifact = artifact_version.c
    summary_id = await context.connection.scalar(
        select(artifact.id).where(
            artifact.id == source.version_id,
            artifact.run_id == context.run_id,
            artifact.attempt_id == agent_attempt,
            artifact.status == "published",
            artifact.output_name == "summary",
            artifact.payload_digest == sha256(inputs.summary).hexdigest(),
            artifact.size == len(inputs.summary),
        )
    )
    if summary_id != source.version_id:
        raise ValueError("missing branch source")
    branch = graph.nodes[route.owner]
    if not isinstance(branch, BranchNode):
        raise ValueError("missing branch")
    result = await evaluate_branch(
        context,
        document,
        graph,
        branch,
        route.when,
        sites[0],
        inputs,
        route.input_name,
        limits,
        f"graph.nodes.{route.owner}.config.cases[0].when",
    )
    selection = (
        result
        if isinstance(result, BranchFailure)
        else route.positive
        if result
        else route.negative
    )
    selected = selection if isinstance(selection, str) else None
    now = normalise_timestamp(context.clock())
    node = node_instance.c
    status = "succeeded" if selected else "failed"
    updated = await context.connection.scalar(
        update(node_instance)
        .where(
            node.id == owner_id,
            node.run_id == context.run_id,
            node.node_path == route.owner,
            node.kind == "branch",
            node.status == "pending",
            node.branch_selection.is_(None),
            node.current_attempt_id.is_(None),
            node.attempt_count == 0,
            node.consumed_versions == {},
        )
        .values(
            status=status,
            updated_at=now,
            branch_selection=[selected] if selected else None,
            consumed_versions={route.input_name: source.version_id},
        )
        .returning(node.id)
    )
    if updated != owner_id:
        raise ValueError("stale branch owner")
    if selected:
        await context.event(
            "branch.selected",
            {"node_path": route.owner, "selected_targets": [selected]},
            now,
            owner_id,
        )
    await context.event(
        f"node.{status}",
        {
            "node_path": route.owner,
            "reason": selection.reason.value
            if isinstance(selection, BranchFailure)
            else None,
        },
        now,
        owner_id,
    )
    return selection


async def evaluate_branch(
    context: ExpiryContext,
    document: GraphDocument,
    graph: GraphBody,
    owner: BranchNode,
    expression: str,
    site: CheckedCelSite,
    inputs: BranchInputs,
    input_name: str,
    limits: GraphProjectionReadLimits,
    field: str,
    *,
    condition: bool = True,
) -> bool | str | BranchFailure:
    checked = site.checked
    try:
        summary = parse_structured_output_json(inputs.summary).value
        variables = InputParameterContexts(
            document.type_contracts,
            document.graph.params,
            CheckedInventoryAdmission(limits.cel.typed_work, limits.cel.typed_bytes),
        ).context(graph, owner, expression)
        if isinstance(variables, InputFailure):
            raise ValueError("missing branch types")
        roots: dict[str, JsonObject] = {
            "inputs": {input_name: summary},
            "params": inputs.params,
        }
        admission = ProjectionAdmission(limits.work, limits.scratch_bytes)
        values = {
            key: cut_parameter_value(
                roots[key],
                prepare_parameter_cut_paths(paths.whole, paths.presence, admission),
                admission,
            )
            for key, paths in checked.projections.items()
        }
        evaluator = Evaluator(context.clock)
        try:
            result = await evaluator.evaluate(
                checked,
                values,
                {key: variable.type for key, variable in variables.items()},
                ErrorContext(field),
                ResultType.BOOL if condition else ResultType.STRING,
            )
        finally:
            await evaluator.close()
    except ProjectionRejected as error:
        failure = (
            ErrorKind.BOUND_EXCEEDED
            if error.bound_exceeded
            else ErrorKind.PROJECTION_UNAVAILABLE
        )
    except (
        InventoryAdmissionExhausted,
        StructuredOutputValidationError,
        BindingUnavailable,
        EvaluatorUnavailable,
    ):
        raise ValueError("branch preparation unavailable") from None
    else:
        if (condition and isinstance(result, bool)) or (
            not condition and isinstance(result, str)
        ):
            return result
        failure = (
            result.kind
            if isinstance(result, EvaluationError)
            else ErrorKind.WRONG_RESULT_TYPE
        )
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(FAILED, field=field, reason=failure.value)
    return BranchFailure(
        ExecutionFailureReason.CEL_BOUND_EXCEEDED
        if failure is ErrorKind.BOUND_EXCEEDED
        else ErrorClass.CONFIG_ERROR
    )
