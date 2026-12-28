import sys
from importlib import import_module
from importlib.metadata import distribution
from pathlib import Path

from kora import Client, Graph, KoraClient, compile_graph
from kora.graph import CompiledGraph, graph, node
from kora.ir.schema_catalogue import builtin_schema


def main(version: str) -> None:
    sdk = distribution("kora-ai")
    if sdk.version != version or sdk.entry_points:
        raise ValueError("Unexpected SDK version or entry points")
    for name in (
        "client",
        "errors",
        "eval",
        "extensions",
        "harness",
        "policy",
        "protocols",
    ):
        import_module(f"kora.{name}")
    if Client is not KoraClient or Graph is not graph or not callable(node.agent):
        raise ValueError("Missing public SDK exports")
    if not builtin_schema("AgentSession", "1"):
        raise ValueError("Missing SDK schema")
    result = compile_graph(Path("examples/support-topic/graph.py"))
    if not isinstance(result, CompiledGraph):
        raise ValueError("SDK could not compile the example graph")


if __name__ == "__main__":
    main(sys.argv[1])
