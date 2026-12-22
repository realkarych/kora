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


def project_body(body: GraphBody, budget: TextBudget) -> TopologyBody:
    nodes: list[TopologyNode] = []
    links: dict[tuple[str, str], set[LinkKind]] = {}
    bindings: list[tuple[str, str, str]] = []

    def link(source: str, target: str, kind: LinkKind) -> None:
        pair = (source, target)
        if pair not in links:
            budget.reserve(len(source) + len(target) + 32)
            links[pair] = set()
        links[pair].add(kind)

    for name, node in sorted(body.nodes.items()):
        budget.reserve(len(name) + 32)
        nodes.append(
            TopologyNode(
                id=name,
                kind=node.kind,
                body=node.config.body
                if isinstance(node, (FanOutNode, SubgraphNode))
                else None,
            )
        )
        if node.inputs is not MISSING:
            for port, ref in node.inputs.items():
                if ref.from_ is not MISSING and ref.from_ in body.nodes:
                    if "input" in links.get((ref.from_, name), ()):
                        budget.reserve(len(ref.from_) + len(name) + 32)
                    budget.reserve(len(port) + 11)
                    link(ref.from_, name, "input")
                    bindings.append((ref.from_, name, port))
        if node.depends_on is not MISSING:
            for parent in node.depends_on:
                link(parent, name, "control")
        if isinstance(node, BranchNode):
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
