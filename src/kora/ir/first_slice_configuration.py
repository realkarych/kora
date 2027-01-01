from dataclasses import dataclass

from pydantic import MISSING

from kora.ir.agent_chain import agent_chain, literal_agent_config
from kora.ir.agent_workspace import (
    MEDIA_OPTIONS,
    local_options,
    repository_request,
    requires_repository,
)
from kora.ir.candidate_selection import candidate_selection_graph, draft_vcs_channel
from kora.ir.checked_review import ROUTE, checked_review
from kora.ir.config import NodeLimits, Retry
from kora.ir.data import IrJsonObjectField
from kora.ir.declarations import IrSourceLocation
from kora.ir.diagnostic_collection import DiagnosticCollection, DiagnosticCollector
from kora.ir.diagnostics import Diagnostic
from kora.ir.document import GraphDocument
from kora.ir.feedback import (
    FEEDBACK_COMMAND,
    FEEDBACK_RETRY_HINT,
    FEEDBACK_RETRY_REFUSAL,
    MAX_FEEDBACK_TOPICS,
    ReportBranchIssue,
    check_report_branch,
    report_join,
    valid_feedback_node,
    valid_feedback_topics,
)
from kora.ir.graph_links import COMPONENT, outputs, safe_source
from kora.ir.inbox import inbox_graph
from kora.ir.link_cycles import cyclic_vertices
from kora.ir.personal_dag import BUILTIN, dag_issue, general_graph, personal_retry
from kora.ir.topology import AgentNode, CommandNode, Graph, Node
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics

Path = tuple[str | int, ...]
KINDS: tuple[str, ...] = ("agent", "command", "human_input")
HINT: str = (
    "Remove the unsupported configuration or use an installation that implements it."
)
COMPLETED: EventSpec = CATALOG.register(
    EventSpec(
        "ir.first_slice_configuration.completed",
        COMPONENT,
        Level.INFO,
        "authored first-slice configuration check completed",
        {
            "authored_configuration_supported": FieldKind.BOOLEAN,
            "errors": FieldKind.INTEGER,
            "errors_omitted": FieldKind.INTEGER,
            "nodes": FieldKind.INTEGER,
            "definitions": FieldKind.INTEGER,
            "triggers": FieldKind.INTEGER,
            "ordering_checked": FieldKind.INTEGER,
            "ordering_unresolved": FieldKind.INTEGER,
        },
    )
)


@dataclass(frozen=True)
class FirstSliceConfigurationResult:
    diagnostics: DiagnosticCollection
    nodes_checked: int
    definitions_checked: int
    triggers_checked: int
    ordering_checked: int
    ordering_unresolved: int

    @property
    def authored_configuration_supported(self) -> bool:
        return self.diagnostics.valid and self.ordering_unresolved == 0


def fixed_report_retry(node: Node) -> bool:
    return (
        isinstance(node, CommandNode)
        and node.config.cmd == FEEDBACK_COMMAND
        and node.retry is not MISSING
    )


class ConfigurationChecks:
    def __init__(self) -> None:
        self.general = False
        self.branch: str | None = None
        self.candidate_selection: bool = False
        self.collector = DiagnosticCollector()
        self.ordering_checked: int = 0
        self.ordering_unresolved: int = 0

    def refuse(
        self,
        message: str,
        path: Path,
        source: IrSourceLocation | MISSING = MISSING,
        name: str | None = None,
        *,
        hint: str = HINT,
    ) -> None:
        self.collector.add(
            Diagnostic(
                code="IR028",
                message=message,
                path=path,
                location=safe_source(source),
                node=name,
                hint=hint,
            )
        )

    def limits(
        self,
        limits: NodeLimits | MISSING,
        path: Path,
        source: IrSourceLocation | MISSING = MISSING,
        name: str | None = None,
    ) -> None:
        if limits is not MISSING and limits.budget_usd is not MISSING:
            self.refuse(
                "USD budgets are unavailable in the first slice.",
                path + ("budget_usd",),
                source,
                name,
            )

    def retry(
        self,
        retry: Retry | MISSING,
        path: Path,
        source: IrSourceLocation | MISSING = MISSING,
        name: str | None = None,
    ) -> None:
        if (
            retry is not MISSING
            and retry.max_attempts is not MISSING
            and retry.max_attempts > 1
        ):
            self.refuse(
                "Additional attempts are unavailable in the first slice.",
                path + ("max_attempts",),
                source,
                name,
            )

    def node(self, node: Node, name: str, path: Path) -> None:
        if node.kind not in KINDS and not (
            (self.general and node.kind in ("branch", "subgraph"))
            or (node.kind == "branch" and name == self.branch and len(path) == 3)
        ):
            self.refuse(
                "This node kind is unavailable in the first slice.",
                path + ("kind",),
                node.source,
                name,
            )
        self.limits(node.limits, path + ("limits",), node.source, name)
        if fixed_report_retry(node):
            self.refuse(
                FEEDBACK_RETRY_REFUSAL,
                path + ("retry",),
                node.source,
                name,
                hint=FEEDBACK_RETRY_HINT,
            )
        elif not (
            self.general
            and node.retry is not MISSING
            and personal_retry(node.retry)
            and (
                isinstance(node, AgentNode)
                and literal_agent_config(node, named=True)
                or isinstance(node, CommandNode)
                and (
                    node.config.cmd[0] == BUILTIN
                    or node.config.timeout_seconds is not MISSING
                )
            )
        ):
            self.retry(node.retry, path + ("retry",), node.source, name)
        if not isinstance(node, AgentNode):
            return
        config = node.config
        if not MEDIA_OPTIONS.isdisjoint(config.model_fields_set):
            if not local_options(config.model_dump(mode="json")) or (
                config.media is not MISSING
                and any(
                    ref.startswith("inputs.")
                    and (node.inputs is MISSING or ref.split(".")[1] not in node.inputs)
                    for ref in config.media
                )
            ):
                self.refuse(
                    "Select one scratch video by relative path or declared input. "
                    "Only native mode requires a provider and MCP.",
                    path + ("config", "media"),
                    node.source,
                    name,
                )
        if requires_repository(node):
            if (
                repository_request(config.model_dump(mode="json", by_alias=True))
                is None
            ):
                self.refuse(
                    "Declare an agent workspace with a Git commit or authorized ref, "
                    "optional image and SKILL.md paths and optional native MCP.",
                    path + ("config", "workspace"),
                    node.source,
                    name,
                )
            return
        for field, enabled, message in (
            (
                "skills",
                config.skills is not MISSING
                and bool(config.skills)
                and not (
                    config.workspace.repo == "local"
                    and local_options(config.model_dump(mode="json"))
                ),
                "Declared skills are unavailable in the first slice.",
            ),
            (
                "subagents",
                config.subagents is not MISSING and bool(config.subagents),
                "Declared subagents are unavailable in the first slice.",
            ),
            (
                "hooks",
                config.hooks is not MISSING and bool(config.hooks),
                "Declared hooks are unavailable in the first slice.",
            ),
            (
                "mcp_servers",
                config.mcp_servers is not MISSING and bool(config.mcp_servers),
                "Declared MCP servers are unavailable in the first slice.",
            ),
            (
                "trust_repo_config",
                config.trust_repo_config is True,
                "Repository configuration trust is unavailable in the first slice.",
            ),
        ):
            if enabled:
                self.refuse(message, path + ("config", field), node.source, name)

    def topology(self, graph: Graph) -> None:
        route = check_report_branch(graph)
        if general_graph(graph):
            self.general = True
            issue = dag_issue(graph)
            if issue is None or fixed_report_retry(graph.nodes[issue.name]):
                self.ordering_checked = len(graph.nodes)
                return
            if not isinstance(route, ReportBranchIssue) or any(
                isinstance(node, CommandNode) and node.config.cmd != FEEDBACK_COMMAND
                for node in graph.nodes.values()
            ):
                prefix: Path = ("graph",)
                nodes = graph.nodes
                name = issue.name
                if issue.body_node is not None and graph.subgraphs is not MISSING:
                    body, name = issue.body_node
                    prefix += ("subgraphs", body)
                    nodes = graph.subgraphs[body].nodes
                self.refuse(
                    issue.message,
                    (*prefix, "nodes", name, *issue.path),
                    nodes[name].source,
                    name,
                    hint=issue.hint or HINT,
                )
                self.ordering_checked = len(graph.nodes)
                return
        if route is not None:
            self.branch = route.owner
            if isinstance(route, ReportBranchIssue):
                self.refuse(
                    route.message,
                    ("graph", "nodes", route.node, *route.path),
                    graph.nodes[route.node].source,
                    route.node,
                    hint=(
                        "Use one agent, a branch on its summary "
                        "and two terminal report commands."
                    ),
                )
                return
            self.ordering_checked = len(graph.nodes)
            return
        if agent_chain(graph) is not None or report_join(graph) is not None:
            self.ordering_checked = len(graph.nodes)
            return
        if candidate_selection_graph(graph) is not None:
            self.candidate_selection = True
            self.ordering_checked = len(graph.nodes)
            return
        names = {node.kind: name for name, node in graph.nodes.items()}
        review = inbox_graph(graph.nodes)
        sequence = ("agent", "human_input") if review else KINDS[: len(graph.nodes)]
        if (
            not sequence
            or len(graph.nodes) != len(sequence)
            or set(names) != set(sequence)
            or (
                len(sequence) == 2
                and not review
                and not valid_feedback_node(
                    graph.nodes[names["command"]], names["agent"]
                )
            )
        ):
            self.refuse(
                "Declare one agent, two agents linked by draft, "
                "an agent with the feedback report command, "
                "a checked report branch, a two-agent comparison or an agent, "
                "command and human-input chain.",
                ("graph", "nodes"),
                graph.source,
            )
            return
        if len(sequence) == 2 and not review:
            agent_name = names["agent"]
            agent = graph.nodes[agent_name]
            if not valid_feedback_topics(agent):
                self.refuse(
                    "Built-in feedback_report requires bounded topic identifiers.",
                    ("graph", "nodes", agent_name, "config", "output_schema"),
                    agent.source,
                    agent_name,
                    hint=(
                        "Require a groups array and a topic in each group. "
                        f"Use const or a unique enum with up to {MAX_FEEDBACK_TOPICS} "
                        "distinct topics overall. Use the message ID syntax."
                    ),
                )
        edges: dict[str, set[str]] = {name: set() for name in graph.nodes}
        unresolved: set[str] = set()
        for name, node in graph.nodes.items():
            if node.depends_on is not MISSING:
                for dependency in node.depends_on:
                    if dependency in graph.nodes:
                        edges[name].add(dependency)
                    else:
                        unresolved.add(name)
            if node.inputs is MISSING:
                continue
            for input_name, value in node.inputs.items():
                producer = value.from_
                if producer == "$params":
                    if len(sequence) <= 2 and (
                        value.type != "StructuredOutput"
                        or value.output is not MISSING
                        or value.optional is True
                        or value.path is not MISSING
                    ):
                        self.refuse(
                            "Bind all parameters as a required StructuredOutput.",
                            ("graph", "nodes", name, "inputs", input_name),
                            node.source,
                            name,
                        )
                    continue
                if producer is MISSING or producer not in graph.nodes:
                    unresolved.add(name)
                    continue
                edges[name].add(producer)
                if value.output not in outputs(graph.nodes[producer]):
                    unresolved.add(name)
        unresolved.update(cyclic_vertices(edges))
        for index, kind in enumerate(sequence):
            name = names[kind]
            previous = None if index == 0 else names[sequence[index - 1]]
            participants = edges[name] | {name}
            if previous is not None:
                participants.add(previous)
            if participants & unresolved:
                self.ordering_unresolved += 1
                continue
            self.ordering_checked += 1
            if edges[name] - {names[value] for value in sequence[:index]} or (
                previous is not None and previous not in edges[name]
            ):
                self.refuse(
                    "The declared dependencies do not follow the first-slice chain.",
                    ("graph", "nodes", name),
                    graph.nodes[name].source,
                    name,
                )


def review_field(target: Node | None, name: str) -> bool:
    if isinstance(target, AgentNode):
        schema = target.config.output_schema
    elif isinstance(target, CommandNode):
        fields = [
            out for out in target.outputs.values() if out.type == "StructuredOutput"
        ]
        if len(fields) != 1:
            return False
        schema = fields[0].schema_
    else:
        return False
    if not isinstance(schema, IrJsonObjectField):
        return False
    properties = schema.get("properties")
    required = schema.get("required")
    field = properties.get(name) if isinstance(properties, dict) else None
    return (
        isinstance(required, list)
        and name in required
        and isinstance(field, dict)
        and field.get("type") == "string"
    )


def validate_first_slice_configuration(
    document: GraphDocument,
) -> FirstSliceConfigurationResult:
    checks = ConfigurationChecks()
    graph = document.graph
    if checked_review(document) is not None:
        checks.branch = ROUTE
        checks.ordering_checked = len(graph.nodes)
    else:
        checks.topology(graph)
    if checks.candidate_selection and not draft_vcs_channel(document.runtime):
        checks.refuse(
            "Candidate selection graphs require a draft VCS approval channel.",
            ("runtime", "approval_channels", "vcs", "draft"),
            graph.source,
        )
    if graph.review is not MISSING and not review_field(
        graph.nodes.get(graph.review.step), graph.review.field
    ):
        checks.refuse(
            "Review requires a declared step with a required string output field.",
            ("graph", "review"),
            graph.source,
        )
    triggers = () if graph.triggers is MISSING else graph.triggers
    for index, trigger in enumerate(triggers):
        if trigger.kind != "manual":
            checks.refuse(
                "Nonmanual starts are unavailable in the first slice.",
                ("graph", "triggers", index, "kind"),
                graph.source,
            )
    if graph.target is not MISSING:
        checks.refuse(
            "Graph targets are unavailable in the first slice.",
            ("graph", "target"),
            graph.source,
        )
    definitions = {} if graph.subgraphs is MISSING else graph.subgraphs
    if definitions and not checks.general:
        checks.refuse(
            "Stored subgraphs are unavailable in the first slice.",
            ("graph", "subgraphs"),
            graph.source,
        )
    nodes = 0
    for name, node in graph.nodes.items():
        nodes += 1
        checks.node(node, name, ("graph", "nodes", name))
    for body_name, body in definitions.items():
        path = ("graph", "subgraphs", body_name)
        checks.limits(body.limits, path + ("limits",), body.source)
        if not (
            checks.general and body.retry is not MISSING and personal_retry(body.retry)
        ):
            checks.retry(body.retry, path + ("retry",), body.source)
        for name, node in body.nodes.items():
            nodes += 1
            checks.node(node, name, path + ("nodes", name))
    runtime = document.runtime
    checks.limits(runtime.limits, ("runtime", "limits"))
    checks.retry(runtime.infrastructure_retry, ("runtime", "infrastructure_retry"))
    if runtime.budget_headroom_pct is not MISSING:
        checks.refuse(
            "USD budget headroom is unavailable in the first slice.",
            ("runtime", "budget_headroom_pct"),
        )
    provider = runtime.provider_retry
    if (
        provider is not MISSING
        and provider.max_wait is not MISSING
        and any(character in "123456789" for character in provider.max_wait)
    ):
        checks.refuse(
            "Provider waits are unavailable in the first slice.",
            ("runtime", "provider_retry", "max_wait"),
        )
    result = FirstSliceConfigurationResult(
        checks.collector.finish(),
        nodes,
        len(definitions),
        len(triggers),
        checks.ordering_checked,
        checks.ordering_unresolved,
    )
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(
            COMPLETED,
            authored_configuration_supported=result.authored_configuration_supported,
            errors=len(result.diagnostics.errors) + result.diagnostics.errors_omitted,
            errors_omitted=result.diagnostics.errors_omitted,
            nodes=result.nodes_checked,
            definitions=result.definitions_checked,
            triggers=result.triggers_checked,
            ordering_checked=result.ordering_checked,
            ordering_unresolved=result.ordering_unresolved,
        )
    return result
