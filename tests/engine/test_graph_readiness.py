import pytest

from kora.db.dependency_reads import BodyIteration
from kora.db.identifiers import encode
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.readiness import ReadinessRejected, graph_readiness
from kora.ir.topology import Graph, Subgraph
from tests.engine.graph_output_cases import child
from tests.engine.join_support import join_ir
from tests.engine.subgraph_support import loop_ir

SCOPE = GraphResourceScope(encode(1), encode(2), encode(3))
PIN = GraphVersionPin(SCOPE.graph_id, SCOPE.version_id, "a" * 64)


def test_join_keeps_input_order_but_orders_distinct_edges_by_dependency() -> None:
    raw = join_ir("one_success", optional=True, slots=None, routed=True)
    graph = Graph.model_validate(raw["graph"])

    prepared = graph_readiness(SCOPE, PIN, graph)

    assert tuple(node.path for node in prepared.nodes) == (
        "find",
        "decide",
        "left",
        "right",
        "join",
    )
    find, decide, left, _, join = prepared.nodes
    assert find.predecessors == find.required_predecessors == ()
    assert find.inputs[0].producer == "$params"
    assert decide.targets == ("left", "right")
    assert left.predecessors == ("find", "decide")
    assert tuple(entry.producer for entry in join.inputs) == ("right", "left")
    assert join.predecessors == ("decide", "left", "right")
    assert join.required_predecessors == ("left",)


def test_personal_branch_preserves_choices_for_an_optional_join() -> None:
    raw = join_ir("one_success", optional=True, slots=None, routed=True)
    nodes = child(raw, "graph", "nodes")
    del child(nodes, "join")["depends_on"]
    child(nodes, "join", "inputs", "first")["optional"] = True
    for name in ("left", "right"):
        del child(nodes, name)["trigger_rule"]
    graph = Graph.model_validate(raw["graph"])

    prepared = graph_readiness(SCOPE, PIN, graph)

    by_path = {node.path: node for node in prepared.nodes}
    assert by_path["decide"].choices == (("left",), ("right",))
    assert by_path["join"].predecessors == ("left", "right")
    assert by_path["join"].required_predecessors == ()


def test_body_resolves_invariant_producer_and_excludes_failure_target() -> None:
    raw = loop_ir(2, "10m")
    graph = Subgraph.model_validate(child(raw, "graph", "subgraphs", "trial"))
    body = BodyIteration(encode(4), "loop", 2)

    prepared = graph_readiness(SCOPE, PIN, graph, body)

    nodes = {node.path: node for node in prepared.nodes}
    assert nodes["seed"].invariant
    assert nodes["seed"].inputs[0].producer_kind is None
    assert nodes["find"].instance_path == "loop@2.find"
    assert nodes["find"].inputs[0].invariant
    assert nodes["find"].inputs[0].producer_kind == "agent"
    assert nodes["exit"].targets == ("end",)
    assert nodes["exit"].predecessors == ("find", "left", "right")


def test_branch_target_requires_explicit_control_edge_even_with_data_edge() -> None:
    raw = join_ir("one_success", optional=True, slots=None, routed=True)
    left = child(raw, "graph", "nodes", "left")
    del left["depends_on"]
    child(left, "inputs", "source")["from"] = "decide"
    graph = Graph.model_validate(raw["graph"])

    with pytest.raises(ReadinessRejected) as rejected:
        graph_readiness(SCOPE, PIN, graph)

    assert str(rejected.value) == "graph readiness view is unavailable"
