from collections.abc import Callable
from dataclasses import dataclass

from pydantic import MISSING

from kora.ir.agent_secrets import (
    NamespaceSecretPolicy,
    RuntimeEnforcement,
    agent_secret_findings,
)
from kora.ir.approval_defaults import validate_approval_defaults
from kora.ir.approval_predicates import validate_approval_response_predicates
from kora.ir.branch_expressions import validate_branch_expressions
from kora.ir.cli_approval_installation import cli_approval_installation_findings
from kora.ir.config import AgentConfig, CommandConfig
from kora.ir.diagnostic_collection import DiagnosticCollection, DiagnosticCollector
from kora.ir.diagnostics import Diagnostic
from kora.ir.document import GraphDocument
from kora.ir.edge_types import validate_edge_types
from kora.ir.export_types import validate_export_types
from kora.ir.expression_syntax import validate_expression_syntax
from kora.ir.fan_out_types import validate_fan_out_types
from kora.ir.feedback import (
    report_branch,
    report_join,
    valid_feedback_node,
    valid_feedback_topics,
)
from kora.ir.first_slice_configuration import validate_first_slice_configuration
from kora.ir.graph_links import COMPONENT, safe_source, validate_graph_links
from kora.ir.inbox import inbox_graph
from kora.ir.inline_schemas import validate_inline_schemas
from kora.ir.input_paths import validate_input_paths
from kora.ir.network_policies import network_policy_findings
from kora.ir.output_schemas import validate_output_schemas
from kora.ir.parameter_issue import ParameterIssue
from kora.ir.retry_expressions import validate_retry_expressions
from kora.ir.root_previous_attempts import validate_root_previous_attempt_refs
from kora.ir.secret_aliases import validate_secret_aliases
from kora.ir.subgraph_interfaces import validate_subgraph_interfaces
from kora.ir.target_parameter_types import validate_known_target_parameter_types
from kora.ir.text import PLACEHOLDERS
from kora.ir.tool_policies import validate_tool_policies
from kora.ir.topology import AgentNode, HumanInputNode, Node
from kora.ir.trigger_expressions import validate_sensor_trigger_expressions
from kora.ir.type_declarations import validate_type_declarations
from kora.ir.type_schemas import validate_type_schemas
from kora.ir.wait_expressions import validate_wait_expressions
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics

Path = tuple[str | int, ...]
LOCAL_RUNTIME: str = "local"
INSTALLATION_HINT: str = (
    "Remove the unsupported configuration or use an installation that implements it."
)
HARNESS_HINT: str = "Select the harness this installation is configured with."
COMPLETED: EventSpec = CATALOG.register(
    EventSpec(
        "ir.deployment_checks.completed",
        COMPONENT,
        Level.DEBUG,
        "deployment document checks completed",
        {
            "complete": FieldKind.BOOLEAN,
            "errors": FieldKind.INTEGER,
            "warnings": FieldKind.INTEGER,
        },
    )
)


@dataclass(frozen=True, slots=True)
class DeploymentSelection:
    harness: str
    runtime: RuntimeEnforcement
    personal_codex: bool = False
    report_parameter_issue: Callable[[bytes], ParameterIssue | None] | None = None
    team_codex: bool = False
    selection_parameter_issue: Callable[[bytes], ParameterIssue | None] | None = None
    reads_heads: bool = False


@dataclass(frozen=True, slots=True)
class AuthoredCheckResult:
    diagnostics: DiagnosticCollection
    complete: bool


@dataclass(frozen=True, slots=True)
class DeploymentCheckResult(AuthoredCheckResult):
    @property
    def deployable(self) -> bool:
        return self.complete and self.diagnostics.valid


def _authored_outcomes(
    document: GraphDocument,
) -> tuple[tuple[DiagnosticCollection, bool], ...]:
    links = validate_graph_links(document)
    declarations = validate_type_declarations(document)
    type_schemas = validate_type_schemas(document)
    inline_schemas = validate_inline_schemas(document)
    output_schemas = validate_output_schemas(document)
    edges = validate_edge_types(document)
    exports = validate_export_types(document)
    interfaces = validate_subgraph_interfaces(document)
    fan_outs = validate_fan_out_types(document)
    syntax = validate_expression_syntax(document)
    input_paths = validate_input_paths(document)
    secrets = validate_secret_aliases(document)
    policies = validate_tool_policies(document)
    previous = validate_root_previous_attempt_refs(document)
    targets = validate_known_target_parameter_types(document)
    defaults = validate_approval_defaults(document)
    predicates = validate_approval_response_predicates(document)
    branches = validate_branch_expressions(document)
    retries = validate_retry_expressions(document)
    waits = validate_wait_expressions(document)
    sensors = validate_sensor_trigger_expressions(document)
    configuration = validate_first_slice_configuration(document)
    return (
        (links.diagnostics, links.links_valid),
        (declarations.diagnostics, declarations.declarations_valid),
        (type_schemas.diagnostics, type_schemas.schemas_valid),
        (inline_schemas.diagnostics, inline_schemas.inline_schemas_valid),
        (output_schemas.diagnostics, output_schemas.output_schemas_valid),
        (edges.diagnostics, edges.edge_types_valid),
        (exports.diagnostics, exports.export_types_valid),
        (interfaces.diagnostics, interfaces.interfaces_valid),
        (fan_outs.diagnostics, fan_outs.fan_out_types_valid),
        (syntax.diagnostics, syntax.syntax_valid),
        (input_paths.diagnostics, input_paths.input_paths_valid),
        (secrets.diagnostics, secrets.secret_aliases_valid),
        (policies.diagnostics, policies.tool_policies_valid),
        (previous.diagnostics, previous.root_previous_attempt_refs_valid),
        (targets.diagnostics, targets.known_target_parameter_types_valid),
        (defaults.diagnostics, defaults.approval_defaults_valid),
        (predicates.diagnostics, predicates.approval_predicates_complete),
        (branches.diagnostics, branches.branch_expressions_complete),
        (retries.diagnostics, retries.retry_expressions_complete),
        (waits.diagnostics, waits.wait_expressions_complete),
        (sensors.diagnostics, sensors.expressions_valid),
        (configuration.diagnostics, configuration.authored_configuration_supported),
    )


def node_refusal(
    code: str, message: str, path: Path, node: Node, name: str
) -> Diagnostic:
    return Diagnostic(
        code=code,
        message=message,
        path=path,
        location=safe_source(node.source),
        node=name,
        hint=HARNESS_HINT if code == "IR018" else INSTALLATION_HINT,
    )


class InstallationChecks:
    def __init__(self, selection: DeploymentSelection) -> None:
        self.selection = selection
        self.collector = DiagnosticCollector()

    def refuse(
        self, code: str, message: str, path: Path, node: Node, name: str
    ) -> None:
        self.collector.add(node_refusal(code, message, path, node, name))

    def node(self, node: Node, name: str, path: Path) -> None:
        config = node.config
        if isinstance(config, AgentConfig) and config.harness != self.selection.harness:
            self.refuse(
                "IR018",
                "The harness is not configured in this installation.",
                path + ("config", "harness"),
                node,
                name,
            )
        if not isinstance(config, AgentConfig | CommandConfig):
            return
        if config.runtime is not MISSING and config.runtime != LOCAL_RUNTIME:
            self.refuse(
                "IR028",
                "Only the local runtime is available in this installation.",
                path + ("config", "runtime"),
                node,
                name,
            )
        if (
            isinstance(config, CommandConfig)
            and config.resources is not MISSING
            and config.resources
        ):
            self.refuse(
                "IR028",
                "Command files are unavailable in this installation.",
                path + ("config", "resources"),
                node,
                name,
            )


def _literal_codex_graph(document: GraphDocument, *, team: bool = False) -> bool:
    graph = document.graph
    if (
        document.runtime.model_dump(mode="json", by_alias=True)
        != {"runtime": "local", "vcs": "git"}
        or document.secrets is not MISSING
    ):
        return False
    agents = [
        (name, node)
        for name, node in graph.nodes.items()
        if isinstance(node, AgentNode)
    ]
    if not team and report_join(graph) is not None:
        return all(_literal_agent(node) for _, node in agents)
    if len(agents) != 1 or (
        len(graph.nodes) not in (1, 2) and report_branch(graph) is None
    ):
        return False
    name, node = agents[0]
    if node.inputs is MISSING or len(node.inputs) != 1:
        return False
    if len(graph.nodes) == 2 and (
        "data" not in node.inputs
        or not (
            (inbox_graph(graph.nodes) and graph.target is MISSING)
            if team
            else valid_feedback_topics(node)
            and any(valid_feedback_node(other, name) for other in graph.nodes.values())
        )
    ):
        return False
    return _literal_agent(node)


def _literal_agent(node: AgentNode) -> bool:
    if node.inputs is MISSING or len(node.inputs) != 1:
        return False
    imported = next(iter(node.inputs.values()))
    config = node.config
    return (
        imported.from_ == "$params"
        and imported.type == "StructuredOutput"
        and imported.path is MISSING
        and imported.output is MISSING
        and imported.optional is not True
        and node.limits is MISSING
        and node.retry is MISSING
        and node.protected_paths is MISSING
        and node.preset is MISSING
        and config.harness == "codex"
        and config.model_dump(mode="json", by_alias=True).keys()
        == {"harness", "workspace", "output_schema", "prompt"}
        and config.workspace.model_dump(mode="json", by_alias=True) == {"repo": "local"}
        and config.output_schema is not MISSING
        and config.output_schema.get("type") == "object"
        and bool(config.prompt.strip())
        and not any(marker in config.prompt for marker in PLACEHOLDERS)
        and len(config.model_dump_json(by_alias=True).encode()) <= 65536
        and {
            name: value.model_dump(mode="json", by_alias=True)
            for name, value in node.outputs.items()
        }
        == {
            "summary": {"type": "StructuredOutput"},
            "session": {"type": "AgentSession"},
        }
    )


def installation_findings(
    document: GraphDocument, selection: DeploymentSelection
) -> DiagnosticCollection:
    checks = InstallationChecks(selection)
    graph = document.graph
    if not selection.personal_codex and report_join(graph) is not None:
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Comparisons require the personal Codex installation.",
                path=("graph", "nodes"),
                hint=INSTALLATION_HINT,
            )
        )
    if not selection.personal_codex and report_branch(graph) is not None:
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Report branches require the personal Codex installation.",
                path=("graph", "nodes"),
                hint=INSTALLATION_HINT,
            )
        )
    if selection.team_codex and (
        selection.personal_codex
        or graph.subgraphs is not MISSING
        or not _literal_codex_graph(document, team=True)
    ):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="The graph is incompatible with team Codex execution.",
                path=("graph", "nodes"),
                hint=(
                    "Use one local Codex step with a literal prompt, "
                    "one $params input and a summary schema."
                ),
            )
        )
    if not selection.team_codex and inbox_graph(graph.nodes):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Inbox review requires team Codex execution.",
                path=("graph", "nodes"),
            )
        )
    if selection.personal_codex and not _literal_codex_graph(document):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="The graph is incompatible with personal Codex execution.",
                path=("graph", "nodes"),
                hint=(
                    "Use a supported local Codex graph with literal prompts, "
                    "$params inputs and summary schemas. Use the installed "
                    "feedback report command for comparisons."
                ),
            )
        )
    if document.runtime.runtime != LOCAL_RUNTIME:
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Only the local runtime is available in this installation.",
                path=("runtime", "runtime"),
                hint=INSTALLATION_HINT,
            )
        )
    for name, node in graph.nodes.items():
        checks.node(node, name, ("graph", "nodes", name))
    bodies = {} if graph.subgraphs is MISSING else graph.subgraphs
    for body_name, body in bodies.items():
        for name, node in body.nodes.items():
            checks.node(node, name, ("graph", "subgraphs", body_name, "nodes", name))
    return checks.collector.finish()


def approval_installation_findings(
    document: GraphDocument, *, reads_heads: bool = False
) -> DiagnosticCollection:
    collector = DiagnosticCollector()
    if inbox_graph(document.graph.nodes):
        return collector.finish()
    for name, node in document.graph.nodes.items():
        if not isinstance(node, HumanInputNode):
            continue
        for suffix, message in cli_approval_installation_findings(
            node, document.graph.nodes, reads_heads=reads_heads
        ):
            collector.add(
                node_refusal(
                    "IR028", message, ("graph", "nodes", name, *suffix), node, name
                )
            )
    return collector.finish()


def merge_diagnostics(
    collections: tuple[DiagnosticCollection, ...],
) -> DiagnosticCollection:
    collector = DiagnosticCollector()
    errors_omitted = 0
    warnings_omitted = 0
    for collection in collections:
        for error in collection.errors:
            collector.add(error)
        for warning in collection.warnings:
            collector.add(warning, "warning")
        errors_omitted += collection.errors_omitted
        warnings_omitted += collection.warnings_omitted
    merged = collector.finish()
    return DiagnosticCollection(
        merged.errors,
        merged.warnings,
        merged.errors_omitted + errors_omitted,
        merged.warnings_omitted + warnings_omitted,
    )


def _check_outcomes(
    outcomes: tuple[tuple[DiagnosticCollection, bool], ...],
) -> AuthoredCheckResult:
    diagnostics = merge_diagnostics(tuple(collection for collection, _ in outcomes))
    complete = not diagnostics.valid or all(established for _, established in outcomes)
    return AuthoredCheckResult(diagnostics, complete)


def check_authored_document(document: GraphDocument) -> AuthoredCheckResult:
    return _check_outcomes(_authored_outcomes(document))


def check_deployment_document(
    document: GraphDocument,
    selection: DeploymentSelection,
    policy: NamespaceSecretPolicy,
) -> DeploymentCheckResult:
    runtimes = {LOCAL_RUNTIME: selection.runtime}
    outcomes = (
        *_authored_outcomes(document),
        (installation_findings(document, selection), True),
        (
            approval_installation_findings(document, reads_heads=selection.reads_heads),
            True,
        ),
        (agent_secret_findings(document, runtimes, policy), True),
        (network_policy_findings(document, runtimes, policy), True),
    )
    checked = _check_outcomes(outcomes)
    diagnostics = checked.diagnostics
    observed = current_diagnostics()
    if observed is not None:
        observed.logger(COMPONENT).emit(
            COMPLETED,
            complete=checked.complete,
            errors=len(diagnostics.errors) + diagnostics.errors_omitted,
            warnings=len(diagnostics.warnings) + diagnostics.warnings_omitted,
        )
    return DeploymentCheckResult(diagnostics, checked.complete)
