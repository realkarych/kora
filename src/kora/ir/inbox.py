from collections.abc import Mapping
from dataclasses import dataclass

from kora.ir.json import JsonObject, JsonValue
from kora.ir.topology import Node


@dataclass(frozen=True, slots=True)
class InboxStep:
    agent: str
    name: str
    question: str

    def declaration(self) -> JsonObject:
        return {
            "kind": "human_input",
            "description": self.question,
            "inputs": {
                "result": {
                    "type": "StructuredOutput",
                    "from": self.agent,
                    "output": "summary",
                }
            },
            "config": {"channel": "inbox", "timeout": "1h", "on_expiry": "fail"},
            "outputs": {"response": {"type": "StructuredOutput"}},
        }


def inbox_step(nodes: Mapping[str, JsonValue]) -> InboxStep | None:
    if len(nodes) != 2:
        return None
    for name, node in nodes.items():
        if not isinstance(node, dict) or node.get("kind") != "human_input":
            continue
        agent = next(key for key in nodes if key != name)
        source = nodes[agent]
        question = node.get("description")
        if (
            isinstance(source, dict)
            and source.get("kind") == "agent"
            and isinstance(question, str)
            and question.strip()
            and len(question) <= 512
            and question.isprintable()
        ):
            step = InboxStep(agent, name, question)
            if {
                key: value for key, value in node.items() if key != "source"
            } == step.declaration():
                return step
    return None


def inbox_graph(nodes: Mapping[str, Node]) -> bool:
    return (
        len(nodes) == 2
        and inbox_step(
            {
                name: node.model_dump(mode="json", by_alias=True)
                for name, node in nodes.items()
            }
        )
        is not None
    )
