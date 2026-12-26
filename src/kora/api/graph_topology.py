from pydantic import MISSING

from kora.db.graph_value_json import TextBudget
from kora.ir.topology import BranchNode, FanOutNode, Graph, GraphBody, SubgraphNode
from kora.models.graph_topology import (
    GraphTopology,
    LinkKind,
    TopologyBody,
    TopologyEdge,
    TopologyNode,
)
from kora.models.launchable_graphs import GRAPH_RESPONSE_BYTES, LaunchableGraph

ELEMENT_OVERHEAD_BYTES = 32
INPUT_OVERHEAD_BYTES = 11


def project_body(body: GraphBody, budget: TextBudget) -> TopologyBody:
    nodes: list[TopologyNode] = []
    links: dict[tuple[str, str], set[LinkKind]] = {}
    bindings: list[tuple[str, str, str]] = []

    def link(source: str, target: str, kind: LinkKind) -> None:
        pair = (source, target)
        if pair not in links:
            budget.reserve(len(source) + len(target) + ELEMENT_OVERHEAD_BYTES)
            links[pair] = set()
        links[pair].add(kind)

    for name, node in sorted(body.nodes.items()):
        budget.reserve(len(name) + ELEMENT_OVERHEAD_BYTES)
        nodes.append(
            TopologyNode(
                id=name,
                kind=node.kind,
                body=node.config.body
                if isinstance(node, (FanOutNode, SubgraphNode))
                else None,
            )
        )
        inputs = () if node.inputs is MISSING else node.inputs.items()
        for port, ref in inputs:
            source = ref.from_
            if source is MISSING or source not in body.nodes:
                continue
            if "input" in links.get((source, name), ()):
                budget.reserve(len(source) + len(name) + ELEMENT_OVERHEAD_BYTES)
            budget.reserve(len(port) + INPUT_OVERHEAD_BYTES)
            link(source, name, "input")
            bindings.append((source, name, port))
        if node.depends_on is not MISSING:
            for parent in node.depends_on:
                link(parent, name, "control")
        if not isinstance(node, BranchNode):
            continue
        for case in node.config.cases:
            for target in case.to:
                link(name, target, "branch")
        if node.config.else_ is not MISSING:
            for target in node.config.else_:
                link(name, target, "branch")
    return TopologyBody(
        nodes=tuple(nodes),
        edges=tuple(
            TopologyEdge(source=source, target=target, kinds=tuple(sorted(kinds)))
            for (source, target), kinds in sorted(links.items())
            if "input" not in kinds
        )
        + tuple(
            TopologyEdge(
                source=source,
                target=target,
                kinds=tuple(sorted(links[source, target])),
                input=port,
            )
            for source, target, port in bindings
        ),
    )


def project_topology(row: LaunchableGraph, graph: Graph) -> GraphTopology:
    budget = TextBudget(GRAPH_RESPONSE_BYTES)
    return GraphTopology(
        graph=row.graph,
        graph_version_id=row.graph_version_id,
        number=row.number,
        root=project_body(graph, budget),
        subgraphs={}
        if graph.subgraphs is MISSING
        else {
            name: project_body(body, budget)
            for name, body in sorted(graph.subgraphs.items())
        },
    )
