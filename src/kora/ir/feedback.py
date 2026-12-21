from dataclasses import dataclass
from enum import StrEnum

from pydantic import MISSING

from kora.ir.json import JsonObject, JsonValue
from kora.ir.topology import AgentNode, BranchNode, CommandNode, Graph, Node

FEEDBACK_COMMAND = ("python", "-m", "kora.standalone.feedback_report")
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


def report_branch(graph: Graph) -> ReportBranch | None:
    nodes = graph.nodes
    if len(nodes) != 4:
        return None
    agents = [
        (name, node) for name, node in nodes.items() if isinstance(node, AgentNode)
    ]
    branches = [
        (name, node) for name, node in nodes.items() if isinstance(node, BranchNode)
    ]
    if len(agents) != 1 or len(branches) != 1:
        return None
    agent, producer = agents[0]
    owner, branch = branches[0]
    config = branch.config
    if (
        producer.depends_on is not MISSING
        or producer.inputs is MISSING
        or set(producer.inputs) != {"data"}
        or producer.inputs["data"].model_dump(mode="json", by_alias=True)
        != {"type": "StructuredOutput", "from": "$params"}
        or branch.inputs is MISSING
        or len(branch.inputs) != 1
        or len(config.cases) != 1
        or len(config.cases[0].to) != 1
        or config.else_ is MISSING
        or len(config.else_) != 1
    ):
        return None
    case = config.cases[0]
    route = ReportBranch(
        agent, owner, next(iter(branch.inputs)), case.when, case.to[0], config.else_[0]
    )
    if (
        route.positive == route.negative
        or branch.model_dump(
            mode="json", by_alias=True, exclude={"description", "source"}
        )
        != route.declaration()
    ):
        return None
    for target in (route.positive, route.negative):
        node = nodes.get(target)
        if not isinstance(node, CommandNode):
            return None
        declared = node.model_dump(
            mode="json", by_alias=True, exclude={"description", "source"}
        )
        if not any(
            declared == feedback_node(agent, mode, owner)
            for mode in (ReportMode.SELECT, ReportMode.REVIEW)
        ):
            return None
    schema = producer.config.output_schema
    if schema is MISSING or schema.get("type") != "object":
        return None
    required, properties = schema.get("required"), schema.get("properties")
    if (
        not isinstance(required, list)
        or "ids" not in required
        or not isinstance(properties, dict)
    ):
        return None
    ids = properties.get("ids")
    if not isinstance(ids, dict) or ids.get("type") != "array":
        return None
    items = ids.get("items")
    if not isinstance(items, dict) or items.get("type") != "string":
        return None
    return route


@dataclass(frozen=True, slots=True)
class ReportTarget:
    path: str
    producers: tuple[tuple[str, str], ...]

    def declaration(self) -> JsonObject:
        return _report_node(self.producers)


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
                or schema is MISSING
                or {key: value for key, value in schema.items() if key != "$schema"}
                != {
                    "type": "object",
                    "required": ["ids"],
                    "properties": {
                        "ids": {"type": "array", "items": {"type": "string"}}
                    },
                    "additionalProperties": False,
                }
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
