from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kora.client import KoraClient
    from kora.client import KoraClient as Client
    from kora.graph import Graph, compile_graph
else:

    def __getattr__(name: str) -> object:
        if name in {"Client", "KoraClient"}:
            from kora.client import KoraClient

            return KoraClient
        if name in {"Graph", "compile_graph"}:
            from kora.graph import Graph, compile_graph

            return Graph if name == "Graph" else compile_graph
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["Client", "Graph", "KoraClient", "compile_graph"]
