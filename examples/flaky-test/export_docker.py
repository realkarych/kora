import sys
from pathlib import Path

from kora.errors import CompileIncomplete
from kora.graph import CompileFindings, compile_graph
from kora.ir.document import GraphDocument
from kora.ir.export import render_ir_json


def main() -> None:
    directory = Path(__file__).resolve().parent
    if sys.argv[1:] == ["--learning"]:
        directory /= "learning"
    elif len(sys.argv) != 1:
        raise SystemExit("Usage: export_docker.py [--learning]")
    try:
        compiled = compile_graph(directory / "review.py")
    except CompileIncomplete:
        raise SystemExit("Review graph validation did not complete.") from None
    if isinstance(compiled, CompileFindings):
        raise SystemExit("Cannot compile review.py.")
    document = compiled.document
    runtime = document.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("runtime") != "local":
        raise SystemExit("Expected a local review graph.")
    runtime["runtime"] = "docker"
    sys.stdout.write(render_ir_json(GraphDocument.model_validate(document)) + "\n")


if __name__ == "__main__":
    main()
