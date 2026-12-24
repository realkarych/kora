from dataclasses import dataclass
from enum import StrEnum

from pydantic import MISSING

from kora.ir.json import JsonObject, JsonValue
from kora.ir.topology import AgentNode, BranchNode, CommandNode, Graph, Node

FEEDBACK_COMMAND = ("python", "-m", "kora.standalone.feedback_report")
FEEDBACK_RETRY_REFUSAL = "The fixed feedback_report command does not support retry."
FEEDBACK_RETRY_HINT = (
    "Remove retry from feedback_report. Built-in commands with op= support retry."
)
REPORT_FILE = "report.json"
FEEDBACK_TOPICS = ("billing", "delivery")


class ReportMode(StrEnum):
    RANK = "groups"
    SELECT = "matches"
    REVIEW = "suggestions"


def feedback_config() -> JsonObject:
    return {
        "cmd": list(FEEDBACK_COMMAND),
        "workspace": {"repo": "local"},
        "output_file": REPORT_FILE,
    }


def feedback_node(
    agent: str, mode: ReportMode = ReportMode.RANK, owner: str | None = None
) -> JsonObject:
    return _report_node(((mode.value, agent),), owner)


def _report_node(
    producers: tuple[tuple[str, str], ...], owner: str | None = None
) -> JsonObject:
    inputs: JsonObject = {"data": {"type": "StructuredOutput", "from": "$params"}}
    for name, agent in producers:
        inputs[name] = {"type": "StructuredOutput", "from": agent, "output": "summary"}
    node: JsonObject = {
        "kind": "command",
        "config": feedback_config(),
        "inputs": inputs,
        "outputs": {
            "result": {"type": "CommandResult"},
            "report": {"type": "StructuredOutput"},
        },
    }
    if owner is not None:
        node["depends_on"] = [owner]
    return node


def valid_feedback_node(node: Node, agent: str) -> bool:
    return isinstance(node, CommandNode) and node.model_dump(
        mode="json", by_alias=True, exclude={"description", "source"}
    ) == feedback_node(agent)


def _required_property(schema: JsonObject, name: str) -> JsonObject | None:
    required = schema.get("required")
    properties = schema.get("properties")
    if (
        schema.get("type") != "object"
        or not isinstance(required, list)
        or name not in required
        or not isinstance(properties, dict)
    ):
        return None
    field = properties.get(name)
    return field if isinstance(field, dict) else None


def valid_feedback_topics(agent: Node) -> bool:
    if not isinstance(agent, AgentNode) or agent.config.output_schema is MISSING:
        return False
    groups = _required_property(agent.config.output_schema, "groups")
    if groups is None or groups.get("type") != "array":
        return False
    prefix = groups.get("prefixItems", [])
    return (
        isinstance(prefix, list)
        and all(_valid_group_topics(item) for item in prefix)
        and _valid_group_topics(groups.get("items"))
    )


def _valid_group_topics(item: JsonValue) -> bool:
    if not isinstance(item, dict):
        return False
    topic = _required_property(item, "topic")
    if topic is None or topic.get("type", "string") != "string":
        return False
    const = topic.get("const")
    if "const" in topic and (type(const) is not str or const not in FEEDBACK_TOPICS):
        return False
    if "enum" not in topic:
        return "const" in topic
    choices = topic["enum"]
    return (
        isinstance(choices, list)
        and bool(choices)
        and all(type(choice) is str and choice in FEEDBACK_TOPICS for choice in choices)
        and len(set(choices)) == len(choices)
        and ("const" not in topic or const in choices)
    )


@dataclass(frozen=True, slots=True)
class ReportBranch:
    agent: str
    owner: str
    input_name: str
    when: str
    positive: str
    negative: str

    def declaration(self) -> JsonObject:
        return {
            "kind": "branch",
            "inputs": {
                self.input_name: {
                    "type": "StructuredOutput",
                    "from": self.agent,
                    "output": "summary",
                }
            },
            "config": {
                "cases": [{"when": self.when, "to": [self.positive]}],
                "else": [self.negative],
            },
        }


@dataclass(frozen=True, slots=True)
class ReportBranchIssue:
    owner: str
    node: str
    path: tuple[str, ...]
    message: str


def check_report_branch(graph: Graph) -> ReportBranch | ReportBranchIssue | None:
    nodes = graph.nodes
    if len(nodes) != 4:
        return None
    agents = [
        (name, node) for name, node in nodes.items() if isinstance(node, AgentNode)
    ]
    branches = [
        (name, node) for name, node in nodes.items() if isinstance(node, BranchNode)
    ]
    commands = {name for name, node in nodes.items() if isinstance(node, CommandNode)}
    if len(agents) != 1 or len(branches) != 1 or len(commands) != 2:
        return None
    agent, producer = agents[0]
    owner, branch = branches[0]
    config = branch.config
    if producer.depends_on is not MISSING:
        return ReportBranchIssue(
            owner, agent, ("depends_on",), "The report agent must have no predecessors."
        )
    if (
        producer.inputs is MISSING
        or set(producer.inputs) != {"data"}
        or producer.inputs["data"].model_dump(mode="json", by_alias=True)
        != {"type": "StructuredOutput", "from": "$params"}
    ):
        return ReportBranchIssue(
            owner, agent, ("inputs",), "Bind the report agent's data input to $params."
        )
    if branch.inputs is MISSING or len(branch.inputs) != 1:
        return ReportBranchIssue(
            owner, owner, ("inputs",), "Bind one branch input to the agent summary."
        )
    if (
        len(config.cases) != 1
        or len(config.cases[0].to) != 1
        or config.else_ is MISSING
        or len(config.else_) != 1
        or {config.cases[0].to[0], config.else_[0]} != commands
    ):
        return ReportBranchIssue(
            owner,
            owner,
            ("config",),
            "Route one case and its alternative to distinct report commands.",
        )
    case = config.cases[0]
    route = ReportBranch(
        agent, owner, next(iter(branch.inputs)), case.when, case.to[0], config.else_[0]
    )
    declaration = branch.model_dump(
        mode="json", by_alias=True, exclude={"description", "source"}
    )
    expected = route.declaration()
    if declaration["inputs"] != expected["inputs"]:
        return ReportBranchIssue(
            owner,
            owner,
            ("inputs",),
            "Bind the branch input to the complete agent summary.",
        )
    if declaration != expected:
        return ReportBranchIssue(
            owner, owner, (), "Use only the branch input, case and alternative."
        )
    reports = tuple(
        feedback_node(agent, mode, owner)
        for mode in (ReportMode.SELECT, ReportMode.REVIEW)
    )
    for target in (route.positive, route.negative):
        declared = nodes[target].model_dump(
            mode="json", by_alias=True, exclude={"description", "source"}
        )
        if declared in reports:
            continue
        if not any(declared.get("inputs") == report["inputs"] for report in reports):
            return ReportBranchIssue(
                owner,
                target,
                ("inputs",),
                "Bind the branch target's data to $params and matches or suggestions "
                "to the complete agent summary.",
            )
        if declared.get("depends_on") != [owner]:
            return ReportBranchIssue(
                owner,
                target,
                ("depends_on",),
                "Make the branch the target's only control dependency.",
            )
        return ReportBranchIssue(
            owner,
            target,
            (),
            "Use the installed feedback report command as the branch target.",
        )
    schema = producer.config.output_schema
    ids = None if schema is MISSING else _required_property(schema, "ids")
    items = ids.get("items") if ids is not None and ids.get("type") == "array" else None
    if not isinstance(items, dict) or items.get("type") != "string":
        return ReportBranchIssue(
            owner,
            agent,
            ("config", "output_schema"),
            "Require an ids array of strings in the report agent's summary.",
        )
    return route


def report_branch(graph: Graph) -> ReportBranch | None:
    checked = check_report_branch(graph)
    return checked if isinstance(checked, ReportBranch) else None


@dataclass(frozen=True, slots=True)
class ReportTarget:
    path: str
    producers: tuple[tuple[str, str], ...]

    def declaration(self) -> JsonObject:
        return _report_node(self.producers)


def valid_comparison_schema(schema: JsonObject | MISSING) -> bool:
    return schema is not MISSING and {
        key: value for key, value in schema.items() if key != "$schema"
    } == {
        "type": "object",
        "required": ["ids"],
        "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
        "additionalProperties": False,
    }


def report_join(graph: Graph) -> ReportTarget | None:
    if len(graph.nodes) != 3:
        return None
    agents: set[str] = set()
    join = None
    for name, node in graph.nodes.items():
        if isinstance(node, CommandNode):
            inputs = node.inputs
            if inputs is MISSING or set(inputs) != {"data", "left", "right"}:
                return None
            producers: list[tuple[str, str]] = []
            for key, source in inputs.items():
                if key == "data":
                    continue
                if not isinstance(source.from_, str):
                    return None
                producers.append((key, source.from_))
            join = ReportTarget(name, tuple(producers))
            if (
                node.model_dump(
                    mode="json", by_alias=True, exclude={"description", "source"}
                )
                != join.declaration()
            ):
                return None
        elif isinstance(node, AgentNode):
            schema = node.config.output_schema
            if (
                node.model_dump(
                    mode="json", by_alias=True, exclude={"description", "source"}
                ).keys()
                != {"kind", "config", "inputs", "outputs"}
                or node.inputs is MISSING
                or set(node.inputs) != {"data"}
                or node.inputs["data"].model_dump(mode="json", by_alias=True)
                != {"type": "StructuredOutput", "from": "$params"}
                or not valid_comparison_schema(schema)
            ):
                return None
            agents.add(name)
        else:
            return None
    if (
        join is None
        or len(agents) != 2
        or agents != {path for _, path in join.producers}
    ):
        return None
    return join
