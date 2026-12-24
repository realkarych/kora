from dataclasses import dataclass
from hashlib import sha256

from pydantic import MISSING
from sqlalchemy import select, update

from kora.cel_eval.binding import BindingUnavailable
from kora.cel_eval.bounds import combined_limit
from kora.cel_eval.errors import (
    ErrorContext,
    ErrorKind,
    EvaluationError,
    EvaluatorUnavailable,
)
from kora.cel_eval.evaluate import ResultType
from kora.cel_eval.thread import Evaluator
from kora.db.cost_reads import bounded_text, required_text
from kora.db.identifiers import is_identifier
from kora.db.tables import artifact_version, event, node_instance
from kora.db.types import normalise_timestamp
from kora.engine.attempt_publication import published_input
from kora.engine.expiry_context import ExpiryContext, bounded_json
from kora.engine.graph_cel_facts import checked_saved_facts
from kora.engine.graph_projection_paths import GraphProjectionReadLimits
from kora.engine.graph_version_identity import CheckedGraphVersionIdentity
from kora.engine.locks import COMPONENT
from kora.engine.report_inputs import BranchValue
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
from kora.ir.json import JsonObject, JsonValue
from kora.ir.node import ErrorClass, EventReason, ExecutionFailureReason
from kora.ir.personal_dag import target_groups
from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output_json,
)
from kora.ir.topology import BranchNode, GraphBody
from kora.ir.transforms import InvalidTransform, project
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
    staged: tuple[BranchValue, ...] = ()


@dataclass(frozen=True, slots=True)
class BranchFailure:
    reason: EventReason


async def prior_branch_failure(
    context: ExpiryContext, owner_id: str, name: str
) -> BranchFailure | None:
    payload = await context.connection.scalar(
        select(bounded_json(event.c.payload, 512))
        .where(
            event.c.namespace_id == context.scope.namespace_id,
            event.c.run_id == context.run_id,
            event.c.node_instance_id == owner_id,
            event.c.attempt_id.is_(None),
            event.c.kind == "node.failed",
        )
        .order_by(event.c.id)
        .limit(1)
    )
    for reason in (ExecutionFailureReason.CEL_BOUND_EXCEEDED, ErrorClass.CONFIG_ERROR):
        if payload == {"node_path": name, "reason": reason.value}:
            return BranchFailure(reason)
    return None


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
    if route is None:
        raise ValueError("invalid branch site")
    selection = await choose_targets(
        context, document, sites, limits, inputs, agent_attempt, route.owner, owner_id
    )
    return selection if isinstance(selection, BranchFailure) else selection[0]


async def _branch_source(
    context: ExpiryContext,
    inputs: BranchInputs,
    attempt_id: str,
    producer: str,
    kind: str,
    output: str,
) -> tuple[str, JsonValue]:
    source = await published_input(
        context.connection, context.run_id, producer, kind, output, "StructuredOutput"
    )
    if source is None:
        raise ValueError("missing published input")
    artifact = artifact_version.c
    row = (
        await context.connection.execute(
            select(
                artifact.attempt_id,
                bounded_text(context.connection, artifact.storage_ref, 2048),
                artifact.size,
                bounded_text(context.connection, artifact.payload_digest, 64),
            ).where(
                artifact.id == source.version_id,
                artifact.run_id == context.run_id,
                artifact.status == "published",
                artifact.output_name == output,
            )
        )
    ).one()
    if row.attempt_id == attempt_id:
        data = inputs.summary
    else:
        staged = next(
            (item for item in inputs.staged if item.producer == producer),
            None,
        )
        if (
            staged is None
            or staged.version_id != source.version_id
            or staged.attempt_id != required_text(row.attempt_id)
            or staged.storage_ref != required_text(row.storage_ref)
            or staged.size != row.size
            or staged.digest != required_text(row.payload_digest)
        ):
            raise ValueError("missing or changed branch source")
        data = staged.payload
    if len(data) != row.size or sha256(data).hexdigest() != row.payload_digest:
        raise ValueError("changed branch source")
    return source.version_id, parse_structured_output_json(data).value


async def choose_targets(
    context: ExpiryContext,
    document: GraphDocument,
    sites: tuple[CheckedCelSite, ...],
    limits: GraphProjectionReadLimits,
    inputs: BranchInputs,
    attempt_id: str,
    name: str,
    owner_id: str,
) -> tuple[str, ...] | BranchFailure:
    graph = document.graph
    branch = graph.nodes[name]
    if not isinstance(branch, BranchNode) or branch.inputs is MISSING:
        raise ValueError("missing branch")
    versions: dict[str, str] = {}
    resolved: JsonObject = {}
    loaded: dict[tuple[str, str], tuple[str, JsonValue]] = {}
    missing = False
    for key, ref in branch.inputs.items():
        if ref.from_ is MISSING or ref.output is MISSING:
            raise ValueError("missing producer")
        port = (ref.from_, ref.output)
        if port not in loaded:
            loaded[port] = await _branch_source(
                context,
                inputs,
                attempt_id,
                ref.from_,
                graph.nodes[ref.from_].kind,
                ref.output,
            )
        versions[key], value = loaded[port]
        try:
            resolved[key] = (
                project(value, ref.path) if ref.path is not MISSING else value
            )
        except InvalidTransform:
            missing = True
    groups = target_groups(branch)
    selection: tuple[str, ...] | BranchFailure = BranchFailure(ErrorClass.CONFIG_ERROR)
    if not missing:
        for index, case in enumerate(branch.config.cases):
            path = ("graph", "nodes", name, "config", "cases", index, "when")
            site = next((entry for entry in sites if entry.path == path), None)
            if site is None:
                raise ValueError("invalid branch site")
            result = await evaluate_branch(
                context,
                document,
                graph,
                branch,
                case.when,
                site,
                inputs,
                "",
                limits,
                f"graph.nodes.{name}.config.cases[{index}].when",
                resolved=resolved,
            )
            if isinstance(result, BranchFailure):
                selection = result
                break
            if result:
                selection = groups[index]
                break
        else:
            selection = groups[-1]
    await record_selection(context, owner_id, name, versions, selection)
    return selection


async def record_selection(
    context: ExpiryContext,
    owner_id: str,
    name: str,
    versions: dict[str, str],
    selection: tuple[str, ...] | BranchFailure,
) -> None:
    selected = None if isinstance(selection, BranchFailure) else selection
    now = normalise_timestamp(context.clock())
    node = node_instance.c
    status = "succeeded" if selected else "failed"
    updated = await context.connection.scalar(
        update(node_instance)
        .where(
            node.id == owner_id,
            node.run_id == context.run_id,
            node.node_path == name,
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
            branch_selection=list(selected) if selected else None,
            consumed_versions=versions,
        )
        .returning(node.id)
    )
    if updated != owner_id:
        raise ValueError("stale branch owner")
    if selected:
        await context.event(
            "branch.selected",
            {"node_path": name, "selected_targets": list(selected)},
            now,
            owner_id,
        )
    await context.event(
        f"node.{status}",
        {
            "node_path": name,
            "reason": selection.reason.value
            if isinstance(selection, BranchFailure)
            else None,
        },
        now,
        owner_id,
    )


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
    resolved: JsonObject | None = None,
) -> bool | str | BranchFailure:
    checked = site.checked
    limit = None
    try:
        if resolved is None:
            resolved = {input_name: parse_structured_output_json(inputs.summary).value}
        variables = InputParameterContexts(
            document.type_contracts,
            document.graph.params,
            CheckedInventoryAdmission(limits.cel.typed_work, limits.cel.typed_bytes),
        ).context(graph, owner, expression)
        if isinstance(variables, InputFailure):
            raise ValueError("missing branch types")
        roots: dict[str, JsonObject] = {
            "inputs": resolved,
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
        limit = error.limit
        failure = (
            ErrorKind.BOUND_EXCEEDED
            if limit is not None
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
        if failure is ErrorKind.BOUND_EXCEEDED:
            limit = combined_limit(values.values())
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        log = diagnostics.logger(COMPONENT)
        if is_identifier(context.run_id):
            log = log.bind(run_id="run_" + context.run_id)
        if failure is ErrorKind.BOUND_EXCEEDED:
            log.emit(FAILED, reason=limit.value if limit else failure.value)
        else:
            log.emit(FAILED, field=field, reason=failure.value)
    return BranchFailure(
        ExecutionFailureReason.CEL_BOUND_EXCEEDED
        if failure is ErrorKind.BOUND_EXCEEDED
        else ErrorClass.CONFIG_ERROR
    )
