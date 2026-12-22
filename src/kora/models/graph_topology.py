from graphlib import TopologicalSorter
from typing import Literal, Self

from pydantic import Field, model_validator

from kora.models.errors import WireRecord
from kora.models.launchable_graphs import GraphName, LaunchableGraph

LinkKind = Literal["branch", "control", "input"]


class TopologyNode(WireRecord):
    id: GraphName
    kind: Literal[
        "agent",
        "command",
        "human_input",
        "branch",
        "fan_out",
        "subgraph",
        "timer",
        "wait_event",
    ]
    body: GraphName | None


class TopologyEdge(WireRecord):
    source: GraphName
    target: GraphName | Literal["$fail_attempt"]
    kinds: tuple[LinkKind, ...] = Field(min_length=1, max_length=3)
    input: GraphName | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class TopologyBody(WireRecord):
    nodes: tuple[TopologyNode, ...] = Field(min_length=1)
    edges: tuple[TopologyEdge, ...]


class GraphTopology(LaunchableGraph):
    root: TopologyBody
    subgraphs: dict[GraphName, TopologyBody] = Field(
        json_schema_extra={"additionalProperties": False}
    )

    @model_validator(mode="after")
    def check_links(self) -> Self:
        calls = TopologicalSorter[str]()
        for name, body in ((None, self.root), *self.subgraphs.items()):
            nodes = {node.id: node for node in body.nodes}
            if len(nodes) != len(body.nodes):
                raise ValueError("Repeated node in a graph body.")
            for node in body.nodes:
                if (node.body is not None) != (node.kind in {"fan_out", "subgraph"}):
                    raise ValueError("Invalid body reference.")
                if node.body is not None:
                    if node.body not in self.subgraphs:
                        raise ValueError("Missing subgraph body.")
                    if name is not None:
                        calls.add(name, node.body)
            links: dict[tuple[str, str], TopologyEdge] = {}
            ports: set[tuple[str, str]] = set()
            order = TopologicalSorter[str]()
            for edge in body.edges:
                source, target = edge.source, edge.target
                previous = links.get((source, target))
                if len(set(edge.kinds)) != len(edge.kinds) or (
                    previous is not None
                    and (
                        previous.input is None
                        or edge.input is None
                        or previous.kinds != edge.kinds
                    )
                ):
                    raise ValueError("Repeated graph link.")
                links[source, target] = edge
                if edge.input is not None:
                    if "input" not in edge.kinds or (target, edge.input) in ports:
                        raise ValueError("Invalid input binding.")
                    ports.add((target, edge.input))
                if source not in nodes or (
                    "branch" in edge.kinds and nodes[source].kind != "branch"
                ):
                    raise ValueError("Invalid link source.")
                if (
                    target == "$fail_attempt"
                    and name is not None
                    and edge.kinds == ("branch",)
                ):
                    continue
                if target not in nodes or (
                    "branch" in edge.kinds and "control" not in edge.kinds
                ):
                    raise ValueError("Invalid link target.")
                order.add(target, source)
            order.prepare()
        calls.prepare()
        return self
