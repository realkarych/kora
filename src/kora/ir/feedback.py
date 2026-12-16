from kora.ir.json import JsonObject
from kora.ir.topology import CommandNode, Node

FEEDBACK_COMMAND = ("python", "-m", "kora.standalone.feedback_report")
REPORT_FILE = "report.json"


def feedback_config() -> JsonObject:
    return {
        "cmd": list(FEEDBACK_COMMAND),
        "workspace": {"repo": "local"},
        "output_file": REPORT_FILE,
    }


def feedback_node(agent: str) -> JsonObject:
    return {
        "kind": "command",
        "config": feedback_config(),
        "inputs": {
            "data": {"type": "StructuredOutput", "from": "$params"},
            "groups": {"type": "StructuredOutput", "from": agent, "output": "summary"},
        },
        "outputs": {
            "result": {"type": "CommandResult"},
            "report": {"type": "StructuredOutput"},
        },
    }


def valid_feedback_node(node: Node, agent: str) -> bool:
    return isinstance(node, CommandNode) and node.model_dump(
        mode="json", by_alias=True, exclude={"description", "source"}
    ) == feedback_node(agent)
