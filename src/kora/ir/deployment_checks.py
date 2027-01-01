from collections.abc import Callable
from dataclasses import dataclass

from pydantic import MISSING

from kora.ir.agent_chain import literal_parameter
from kora.ir.agent_secrets import (
    NamespaceSecretPolicy,
    RuntimeEnforcement,
    agent_secret_findings,
    execution_nodes,
)
from kora.ir.agent_workspace import (
    HARNESS_FIELDS,
    LOCAL_FIELDS,
    PERSONAL_HARNESSES,
    HarnessOptions,
    PersonalHarness,
    RepositoryGrant,
    authorize_command,
    local_options,
    pinned_workspace,
    repository_request,
    requires_repository,
    trusted_command,
    valid_tool_setting,
)
from kora.ir.approval_defaults import validate_approval_defaults
from kora.ir.approval_predicates import validate_approval_response_predicates
from kora.ir.branch_expressions import validate_branch_expressions
from kora.ir.checked_review import checked_review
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
    FEEDBACK_COMMAND,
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
from kora.ir.personal_dag import BUILTIN, general_graph, supported_dag
from kora.ir.personal_extensions import EXTENSIONS
from kora.ir.retry_expressions import validate_retry_expressions
from kora.ir.root_previous_attempts import validate_root_previous_attempt_refs
from kora.ir.secret_aliases import validate_secret_aliases
from kora.ir.subgraph_interfaces import validate_subgraph_interfaces
from kora.ir.target_parameter_types import validate_known_target_parameter_types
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
SECRETS_HINT = "Remove the root secrets field, including an empty object."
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
    personal: bool = False
    report_parameter_issue: Callable[[bytes], ParameterIssue | None] | None = None
    team_agent: bool = False
    selection_parameter_issue: Callable[[bytes], ParameterIssue | None] | None = None
    reads_heads: bool = False
    runtime_name: str = LOCAL_RUNTIME
    recorded_codex: bool = False
    repository_grants: tuple[RepositoryGrant, ...] = ()
    local_team: bool = False
    personal_harnesses: frozenset[PersonalHarness] = frozenset()

    def supports_harness(self, name: str) -> bool:
        return name == self.harness or (
            self.personal
            and not self.team_agent
            and not self.local_team
            and self.runtime_name == LOCAL_RUNTIME
            and name in self.personal_harnesses
        )

    @property
    def supports_team_harness(self) -> bool:
        return self.harness in PERSONAL_HARNESSES and (
            self.harness != "claude"
            or self.supports_dag
            or self.runtime_name == "docker"
        )

    @property
    def supports_dag(self) -> bool:
        return self.personal or (
            self.local_team
            and self.team_agent
            and not self.recorded_codex
            and self.runtime_name == LOCAL_RUNTIME
        )


@dataclass(frozen=True, slots=True)
class AuthoredCheckResult:
    diagnostics: DiagnosticCollection
    complete: bool


@dataclass(frozen=True, slots=True)
class DeploymentCheckResult(AuthoredCheckResult):
    authored_valid: bool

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
        self.personal_policy_refused = False
        self.revisions: dict[str, str] = {}
        self.runtime_message = (
            f"Only the {selection.runtime_name} runtime is available "
            "in this installation."
        )
        self.collector = DiagnosticCollector()

    def refuse(
        self, code: str, message: str, path: Path, node: Node, name: str
    ) -> None:
        self.collector.add(node_refusal(code, message, path, node, name))

    def node(self, node: Node, name: str, path: Path) -> None:
        config = node.config
        if isinstance(config, (AgentConfig, CommandConfig)):
            raw = config.model_dump(mode="json", by_alias=True)
            workspace = pinned_workspace(raw)
            if (
                workspace
                and self.revisions.setdefault(workspace.repo, workspace.rev)
                != workspace.rev
            ):
                self.refuse(
                    "IR028",
                    "Use one revision per repository in a run.",
                    path + ("config", "workspace", "rev"),
                    node,
                    name,
                )
            if isinstance(config, CommandConfig) and trusted_command(raw):
                try:
                    if not self.selection.supports_dag:
                        raise ValueError()
                    authorize_command(
                        raw,
                        self.selection.repository_grants,
                        team=not self.selection.personal,
                    )
                except ValueError:
                    self.refuse(
                        "IR028",
                        "The repository does not authorize this command and timeout.",
                        path + ("config", "cmd"),
                        node,
                        name,
                    )
        if (
            isinstance(config, CommandConfig)
            and len(config.cmd) == 3
            and config.cmd[0] == "kora-builtin"
            and config.cmd[1] in (*EXTENSIONS, "scatter", "collect", "rank")
            and not self.selection.personal
        ):
            self.refuse(
                "IR028",
                "Use a Personal service for this extension.",
                path + ("config",),
                node,
                name,
            )
        if isinstance(config, AgentConfig) and config.model_fields_set & HARNESS_FIELDS:
            if not self.selection.personal and config.tools is not MISSING:
                self.refuse(
                    "IR028",
                    "Only Personal Codex or Pi supports an explicit tools setting.",
                    path + ("config", "tools"),
                    node,
                    name,
                )
            elif self.selection.personal:
                try:
                    if not valid_tool_setting(config.model_dump(mode="json")):
                        raise ValueError()
                    HarnessOptions.model_validate(
                        config.model_dump(include=set(HARNESS_FIELDS))
                    )
                except ValueError:
                    self.refuse(
                        "IR028",
                        "Invalid personal harness options.",
                        path + ("config",),
                        node,
                        name,
                    )
            elif (
                self.selection.team_agent
                or self.selection.local_team
                or self.selection.runtime_name == "docker"
            ):
                self.refuse(
                    "IR028",
                    "Team harness settings are pinned by the installation.",
                    path + ("config",),
                    node,
                    name,
                )
        if isinstance(config, AgentConfig):
            options = config.model_fields_set & LOCAL_FIELDS
            if (
                options
                and config.workspace.repo == "local"
                and (
                    not self.selection.personal
                    or not local_options(config.model_dump(mode="json"))
                )
            ) or (
                (
                    config.disabled_features is not MISSING
                    or "required_mcp" in options
                    or ("media" in options and config.media_mode != "frames")
                )
                and (
                    not self.selection.personal
                    or config.harness != "codex"
                    or not local_options(config.model_dump(mode="json"))
                )
            ):
                self.refuse(
                    "IR028",
                    "Use valid local inputs on a Personal Codex installation.",
                    path + ("config",),
                    node,
                    name,
                )
        if isinstance(node, AgentNode) and requires_repository(node):
            repository = repository_request(
                node.config.model_dump(mode="json", by_alias=True)
            )
            if (
                not self.selection.supports_dag
                or repository is None
                or not any(
                    project.permits(repository)
                    for project in self.selection.repository_grants
                )
            ):
                self.refuse(
                    "IR028",
                    "The agent needs a registered repository, matching revision and "
                    "permission for any requested MCP servers.",
                    path + ("config", "workspace"),
                    node,
                    name,
                )
        if self.selection.supports_dag and isinstance(config, AgentConfig):
            for field, value in (
                ("tool_policy", config.tool_policy),
                ("sandbox", config.sandbox),
                ("permission_mode", config.permission_mode),
                ("network_policy", config.network_policy),
            ):
                if value is not MISSING:
                    self.personal_policy_refused = True
                    self.collector.add(
                        Diagnostic(
                            code="IR028",
                            message=f"Local agents do not support {field}."
                            if self.selection.local_team
                            else f"Personal agents do not support {field}.",
                            path=path + ("config", field),
                            location=safe_source(node.source),
                            node=name,
                            hint=f"Remove {field} from this agent.",
                        )
                    )
        if isinstance(config, AgentConfig) and not self.selection.supports_harness(
            config.harness
        ):
            self.refuse(
                "IR018",
                f"Personal agent {config.harness} is unavailable. Check PATH or "
                f"KORA_PERSONAL_{config.harness.upper()} and restart the service."
                if self.selection.personal and config.harness in PERSONAL_HARNESSES
                else "The harness is not configured in this installation.",
                path + ("config", "harness"),
                node,
                name,
            )
        if not isinstance(config, AgentConfig | CommandConfig):
            return
        if (
            config.runtime is not MISSING
            and config.runtime != self.selection.runtime_name
        ):
            self.refuse(
                "IR028",
                self.runtime_message,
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


def _literal_agent_graph(
    document: GraphDocument,
    *,
    team: bool = False,
    runtime: str = LOCAL_RUNTIME,
    recorded_routes: bool = False,
) -> bool:
    graph = document.graph
    if (
        document.runtime.model_dump(mode="json", by_alias=True)
        != {"runtime": runtime, "vcs": "git"}
        or document.secrets is not MISSING
    ):
        return False
    agents = [
        (name, node)
        for name, node in graph.nodes.items()
        if isinstance(node, AgentNode)
    ]
    if team and any(node.config.workspace.repo != "local" for _, node in agents):
        return False
    if not team and general_graph(graph):
        return supported_dag(graph, recorded_routes=recorded_routes)
    if not team and report_join(graph) is not None:
        return all(literal_parameter(node) is not None for _, node in agents)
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
    return literal_parameter(node) is not None


def _command_hint(
    document: GraphDocument, selection: DeploymentSelection
) -> str | None:
    if not selection.supports_dag or not any(
        isinstance(node.config, CommandConfig)
        and node.config.cmd[0] != BUILTIN
        and node.config.cmd != FEEDBACK_COMMAND
        for _, node, _ in execution_nodes(document)
    ):
        return None
    if selection.personal:
        return (
            "Personal cannot run arbitrary commands. Use a built-in operation "
            "or node.step with a pinned Python module."
        )
    return (
        "Local Team agents cannot run arbitrary commands as graph steps. "
        "Use a built-in operation or run the check outside the graph."
    )


def installation_findings(
    document: GraphDocument,
    selection: DeploymentSelection,
    *,
    recorded_routes: bool = False,
) -> DiagnosticCollection:
    checks = InstallationChecks(selection)
    graph = document.graph
    if graph.rotation is not MISSING and not selection.personal:
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Rotation requires a Personal installation.",
                path=("graph", "rotation"),
                hint=INSTALLATION_HINT,
            )
        )
    if (
        not selection.supports_dag
        and supported_dag(graph)
        and not (len(graph.nodes) == 1 and _literal_agent_graph(document, team=True))
    ):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="General DAGs require a personal or local Team installation.",
                path=("graph", "nodes"),
                hint=INSTALLATION_HINT,
            )
        )
    if not selection.supports_dag and report_join(graph) is not None:
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Comparisons require a personal or local Team installation.",
                path=("graph", "nodes"),
                hint=INSTALLATION_HINT,
            )
        )
    if not selection.supports_dag and report_branch(graph) is not None:
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Report branches need a personal or local Team installation.",
                path=("graph", "nodes"),
                hint=INSTALLATION_HINT,
            )
        )
    secrets_refusal = (
        Diagnostic(
            code="IR028",
            path=("secrets",),
            message="This installation does not support the root secrets field.",
            hint=SECRETS_HINT,
        )
        if document.secrets is not MISSING
        else None
    )
    checked = checked_review(document) is not None
    if checked and (
        not selection.team_agent
        or not selection.recorded_codex
        or selection.runtime_name != LOCAL_RUNTIME
        or selection.harness != "codex"
        or selection.personal
    ):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Checked review requires the recorded team Codex installation.",
                path=("graph", "nodes"),
            )
        )
    if selection.team_agent and (
        not selection.supports_team_harness
        or selection.personal
        or not (
            checked
            or (selection.supports_dag and _literal_agent_graph(document))
            or (
                graph.subgraphs is MISSING
                and (not selection.supports_dag or inbox_graph(graph.nodes))
                and _literal_agent_graph(
                    document, team=True, runtime=selection.runtime_name
                )
            )
        )
    ):
        checks.collector.add(
            secrets_refusal
            or Diagnostic(
                code="IR028",
                message="The graph is incompatible with team agent execution.",
                path=("graph", "nodes"),
                hint=_command_hint(document, selection)
                or (
                    "Use a bounded local graph or a single agent with an Inbox review."
                    if selection.supports_dag
                    else f"Use one {selection.runtime_name} agent step with a literal "
                    "prompt, one $params input and a summary schema."
                ),
            )
        )
    if not selection.team_agent and inbox_graph(graph.nodes):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message="Inbox review requires team agent execution.",
                path=("graph", "nodes"),
            )
        )
    for name, node in graph.nodes.items():
        checks.node(node, name, ("graph", "nodes", name))
    bodies = {} if graph.subgraphs is MISSING else graph.subgraphs
    for body_name, body in bodies.items():
        for name, node in body.nodes.items():
            checks.node(node, name, ("graph", "subgraphs", body_name, "nodes", name))
    if (
        selection.personal
        and (
            selection.harness not in PERSONAL_HARNESSES
            or (
                graph.subgraphs is not MISSING
                and not supported_dag(graph, recorded_routes=recorded_routes)
            )
            or not _literal_agent_graph(document, recorded_routes=recorded_routes)
        )
        and not checks.personal_policy_refused
    ):
        checks.collector.add(
            secrets_refusal
            or Diagnostic(
                code="IR028",
                message="The graph is incompatible with personal agent execution.",
                path=("graph", "nodes"),
                hint=_command_hint(document, selection)
                or (
                    "Use local Claude Code, Codex or Pi agents with literal prompts, "
                    "typed inputs, object schemas, checked branches and built-in "
                    "commands."
                ),
            )
        )
    if document.runtime.runtime != selection.runtime_name or (
        selection.runtime_name != LOCAL_RUNTIME
        and not (selection.team_agent and selection.runtime_name == "docker")
    ):
        checks.collector.add(
            Diagnostic(
                code="IR028",
                message=checks.runtime_message,
                path=("runtime", "runtime"),
                hint=INSTALLATION_HINT,
            )
        )
    return checks.collector.finish()


def approval_installation_findings(
    document: GraphDocument, *, reads_heads: bool = False
) -> DiagnosticCollection:
    collector = DiagnosticCollector()
    if inbox_graph(document.graph.nodes) or checked_review(document) is not None:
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
    runtimes = {selection.runtime_name: selection.runtime}
    authored = _authored_outcomes(document)
    outcomes = (
        *authored,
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
    authored_valid = all(result.valid and complete for result, complete in authored)
    return DeploymentCheckResult(diagnostics, checked.complete, authored_valid)
