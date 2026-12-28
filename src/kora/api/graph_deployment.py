import re
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256

from pydantic import MISSING, ValidationError

from kora.api.graph_cel import GraphCelChecks
from kora.api.graph_deployment_limits import DEPLOYMENT, IR_BYTES
from kora.api.graph_execution_preparation import (
    GraphDeploymentCelRefusal,
    PreparedGraphDeploymentInputs,
    prepare_graph_deployment_inputs,
)
from kora.cel_eval.thread import Evaluator
from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.engine.graph_output_policy import OutputPublicationBinding
from kora.engine.graph_parameter_evaluation import ParameterPublicationBinding
from kora.engine.graph_types import read_document_object
from kora.ir.agent_secrets import NamespaceSecretPolicy
from kora.ir.config import AgentConfig, CommandConfig
from kora.ir.deployment_checks import (
    DeploymentSelection,
    check_deployment_document,
)
from kora.ir.diagnostic_collection import DiagnosticCollection
from kora.ir.diagnostics import Diagnostic
from kora.ir.document import GraphDocument
from kora.ir.graph_json import render_deployment_ir
from kora.ir.json import JsonObject
from kora.ir.topology import AgentNode, Graph

DIGEST_PREFIX = "sha256:"


class DeploymentRefusal(StrEnum):
    DOCUMENT = "document"
    TOO_LARGE = "too_large"
    SELECTORS = "selectors"
    INCOMPLETE = "incomplete"
    BUSY = "busy"


@dataclass(frozen=True, slots=True)
class PreparedDeployment:
    graph_name: str
    inputs: PreparedGraphDeploymentInputs
    source_digest: str
    warnings: DiagnosticCollection
    secret_policy: NamespaceSecretPolicy


@dataclass(frozen=True, slots=True)
class DeploymentFindings:
    diagnostics: DiagnosticCollection


@dataclass(frozen=True, slots=True)
class UnsupportedDeployment(DeploymentFindings):
    ir_digest: str
    secret_policy: NamespaceSecretPolicy


DeploymentPreparation = PreparedDeployment | DeploymentFindings | DeploymentRefusal


IR_FIELDS = frozenset(
    {
        *GraphDocument.model_fields,
        *Graph.model_fields,
        *AgentNode.model_fields,
        *AgentConfig.model_fields,
        *CommandConfig.model_fields,
        "allow",
        "deny",
    }
)


def _shape_failure(error: ValidationError) -> DeploymentFindings:
    issue = error.errors(include_input=False, include_context=False, include_url=False)[
        0
    ]
    location = issue["loc"]
    rule = issue["type"]
    path: list[str | int] = []
    node = None
    tag_index = -1
    for index, part in enumerate(location):
        if index == tag_index:
            continue
        if (
            path == ["graph", "subgraphs"]
            or path == ["graph", "nodes"]
            or (
                len(path) == 4
                and path[:2] == ["graph", "subgraphs"]
                and path[-1] == "nodes"
            )
        ):
            if not isinstance(part, str) or not re.fullmatch(
                r"[a-z][a-z0-9_]{0,63}", part
            ):
                break
            if path[-1] == "nodes":
                node = part
                tag_index = index + 1
        elif isinstance(part, str) and part not in IR_FIELDS:
            break
        path.append(part)
    if tag_index == len(location) and rule in (
        "union_tag_invalid",
        "union_tag_not_found",
    ):
        path.append("kind")
        rule = "node_kind"
    message = {
        "node_kind": (
            "Expected node kind agent, command, human_input, "
            "wait_event, timer, branch, fan_out or subgraph."
        ),
        "missing": "A required IR field is missing.",
        "ir_record_type": "Expected an IR object.",
        "ir_record_field_unknown": "The IR object contains an unsupported field.",
        "tool_policy_type": "Expected a tool policy object with allow or deny lists.",
        "tool_policy_field_unknown": "Tool policy accepts only allow and deny.",
    }.get(rule, "Invalid IR field type or format.")
    finding = Diagnostic(code="API003", path=tuple(path), node=node, message=message)
    return DeploymentFindings(DiagnosticCollection((finding,), (), 0, 0))


def _read(
    ir: JsonObject,
) -> tuple[str, GraphDocument] | DeploymentRefusal | DeploymentFindings:
    try:
        text = render_object(ir, TextBudget(IR_BYTES))
        raw = read_document_object(text, TextBudget(IR_BYTES))
        return text, GraphDocument.model_validate(raw)
    except ValidationError as error:
        return _shape_failure(error)
    except GraphValueRejected as rejected:
        if rejected.reason is GraphValueFailure.BUDGET:
            return DeploymentRefusal.TOO_LARGE
        return DeploymentRefusal.DOCUMENT


def _selected(document: GraphDocument, selectors: GraphDeploymentSelectors) -> bool:
    graph = document.graph
    return (
        graph.id == selectors.route_graph == selectors.request_graph
        and graph.namespace == selectors.authorized_namespace_name
    )


def _source_digest(document: GraphDocument, ir_digest: str) -> str:
    meta = document.meta
    if meta is MISSING or meta.source_digest is MISSING:
        return ir_digest
    return meta.source_digest.removeprefix(DIGEST_PREFIX)


def _cel_findings(refusal: GraphDeploymentCelRefusal) -> DeploymentPreparation:
    result = refusal.result
    if isinstance(result, GraphCelChecks) and not result.diagnostics.valid:
        return DeploymentFindings(result.diagnostics)
    if isinstance(result, DiagnosticCollection) and not result.valid:
        return DeploymentFindings(result)
    return DeploymentRefusal.INCOMPLETE


async def prepare_graph_deployment(
    ir: JsonObject,
    selectors: GraphDeploymentSelectors,
    selection: DeploymentSelection,
    policy: NamespaceSecretPolicy,
    evaluator: Evaluator,
    *,
    binding: OutputPublicationBinding,
    parameter_binding: ParameterPublicationBinding,
) -> DeploymentPreparation:
    read = _read(ir)
    if isinstance(read, DeploymentRefusal | DeploymentFindings):
        return read
    text, document = read
    if not _selected(document, selectors):
        return DeploymentRefusal.SELECTORS
    checks = check_deployment_document(document, selection, policy)
    if not checks.complete:
        return DeploymentRefusal.INCOMPLETE
    if not checks.diagnostics.valid:
        if checks.authored_valid:
            return UnsupportedDeployment(
                checks.diagnostics,
                sha256(render_deployment_ir(ir, IR_BYTES).encode("ascii")).hexdigest(),
                policy,
            )
        return DeploymentFindings(checks.diagnostics)
    try:
        prepared = await prepare_graph_deployment_inputs(
            text,
            (),
            evaluator,
            binding=binding,
            parameter_binding=parameter_binding,
            selectors=selectors,
            storage_identity=None,
            limits=DEPLOYMENT,
        )
    except GraphValueRejected:
        return DeploymentRefusal.INCOMPLETE
    if isinstance(prepared, GraphDeploymentCelRefusal):
        return _cel_findings(prepared)
    return PreparedDeployment(
        document.graph.id,
        prepared,
        _source_digest(document, prepared.logical.digests.ir_digest),
        checks.diagnostics,
        policy,
    )
