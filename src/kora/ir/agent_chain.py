from dataclasses import dataclass

from pydantic import MISSING

from kora.ir.agent_workspace import (
    AGENT_FIELDS,
    HARNESS_FIELDS,
    LOCAL_FIELDS,
    PERSONAL_HARNESSES,
    local_options,
    repository_request,
)
from kora.ir.json import JsonObject
from kora.ir.text import PLACEHOLDERS
from kora.ir.topology import AgentNode, Graph
from kora.ir.vcs_ref_json import canonical_bytes


def literal_agent_config(node: AgentNode, *, named: bool = False) -> bool:
    config = node.config
    raw = config.model_dump(mode="json", by_alias=True)
    port = (
        next(
            (
                key
                for key in node.outputs
                if node.outputs[key].type == "StructuredOutput"
            ),
            "summary",
        )
        if named
        else "summary"
    )
    return (
        node.limits is MISSING
        and (named or node.retry is MISSING)
        and node.protected_paths is MISSING
        and node.preset is MISSING
        and config.harness in PERSONAL_HARNESSES
        and (
            (
                frozenset(raw) - HARNESS_FIELDS - LOCAL_FIELDS == AGENT_FIELDS
                and local_options(raw)
                and raw["workspace"] == {"repo": "local"}
            )
            or repository_request(raw) is not None
        )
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
            port: {"type": "StructuredOutput"},
            "session": {"type": "AgentSession"},
            **(
                {"change": {"type": "VcsRef"}}
                if named
                and port == "summary"
                and "change" in node.outputs
                and repository_request(raw) is not None
                else {}
            ),
        }
    )


def literal_parameter(node: AgentNode) -> str | None:
    if node.inputs is MISSING or len(node.inputs) != 1:
        return None
    name, ref = next(iter(node.inputs.items()))
    if (
        ref.from_ == "$params"
        and ref.type == "StructuredOutput"
        and ref.path is MISSING
        and ref.output is MISSING
        and ref.optional is not True
        and literal_agent_config(node)
    ):
        return name
    return None


def agent_inputs(producer: str | None) -> JsonObject:
    inputs: JsonObject = {"data": {"type": "StructuredOutput", "from": "$params"}}
    if producer is not None:
        inputs["draft"] = {
            "type": "StructuredOutput",
            "from": producer,
            "output": "summary",
        }
    return inputs


@dataclass(frozen=True, slots=True, repr=False)
class AgentChain:
    producer: str
    path: str
    producer_config: bytes
    consumer_config: bytes

    @property
    def producers(self) -> tuple[tuple[str, str], ...]:
        return (("draft", self.producer),)


def agent_chain(graph: Graph) -> AgentChain | None:
    if len(graph.nodes) != 2:
        return None
    producer = consumer = None
    configs: dict[str, bytes] = {}
    for name, node in graph.nodes.items():
        if not isinstance(node, AgentNode) or not literal_agent_config(node):
            return None
        declaration = node.model_dump(
            mode="json", by_alias=True, exclude={"description", "source"}
        )
        if declaration.keys() != {"kind", "inputs", "config", "outputs"}:
            return None
        configs[name] = canonical_bytes(declaration["config"])
        other = next(key for key in graph.nodes if key != name)
        if declaration["inputs"] == agent_inputs(None):
            producer = name
        elif declaration["inputs"] == agent_inputs(other):
            consumer = name
    if producer is None or consumer is None:
        return None
    return AgentChain(producer, consumer, configs[producer], configs[consumer])
