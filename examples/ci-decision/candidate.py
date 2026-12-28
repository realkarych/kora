import sys
from collections.abc import Callable, Sequence
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory

from pydantic import MISSING

from kora.api.graph_protection import ProtectionRejected, prompt_profile
from kora.errors import CompileIncomplete, SourceRefusal
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.graph.source import read_source
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonValue
from kora.ir.standard_schema_policy import SchemaDomain
from kora.ir.structured_json import StructuredOutputValidationError, decode_json
from kora.ir.topology import AgentNode
from kora.models.eval_compare import MAX_CASES, REQUEST_BYTES

HERE = Path(__file__).resolve().parent
GRAPH = HERE / "graph.py"
INSTRUCTIONS = {
    "prefer_assertion": "Do not infer a runner fault from FAILED alone.",
    "quote_mismatch": (
        "For inspect_test, quote both values if the log shows a mismatch."
    ),
}
Answer = tuple[str, str]
Case = tuple[str, str, Answer, Answer, Answer]
CheckSample = Callable[[JsonValue, JsonObject, SchemaDomain, str], JsonObject]


def compiled(path: Path) -> CompiledGraph:
    result = compile_graph(path)
    if isinstance(result, CompileFindings):
        raise SystemExit("Cannot compile the graph.")
    return result


def instruction() -> str:
    graph = GraphDocument.model_validate(compiled(HERE / "improve.py").document).graph
    step = graph.nodes.get("suggest")
    if (
        not isinstance(step, AgentNode)
        or step.config.output_schema is MISSING
        or graph.params is MISSING
    ):
        raise SystemExit("Expected the typed suggestion graph.")
    rehearsal = HERE.parent / "checked-review" / "rehearse.py"
    helpers = run_path(str(rehearsal))
    check: CheckSample = helpers["check_sample"]
    suite: tuple[Sequence[Case], JsonObject] = helpers["ci_cases"](limit=MAX_CASES)
    job, log, expected, previous, _ = suite[0][0]
    check({"job": job, "log": log}, graph.params, SchemaDomain.PARAMETERS, "Target")
    if (
        previous != ("inspect_runner", "test_cart_total FAILED")
        or expected[0] != "inspect_test"
    ):
        raise SystemExit("Review the changed example before proposing a hint.")
    raw = decode_json(sys.stdin.buffer.read(REQUEST_BYTES + 1), max_bytes=REQUEST_BYTES)
    answer = check(raw, step.config.output_schema, SchemaDomain.OUTPUT, "Suggestion")
    hint = answer.get("hint")
    quote = answer.get("quote")
    if not isinstance(quote, str) or not quote.strip() or quote not in log:
        raise SystemExit("The suggestion needs a literal quote from the target.")
    if not isinstance(hint, str) or hint not in INSTRUCTIONS:
        raise SystemExit("No applicable hint.")
    return INSTRUCTIONS[hint]


def preview(digest: str) -> None:
    baseline = prompt_profile(compiled(GRAPH).text, "codex")
    if baseline.source != digest:
        raise SystemExit("The reviewed source digest must match graph.py.")
    addition = instruction()
    source = read_source(GRAPH)
    if sha256(source).hexdigest() != digest:
        raise SystemExit("The baseline changed during review.")
    original = source.decode()
    end = 'Quote a short exact substring of the log that supports the choice."""'
    if original.count(end) != 1 or addition in original:
        raise SystemExit("Review the changed prompt before proposing a hint.")
    candidate = original.replace(end, addition + "\n" + end)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "graph.py"
        path.write_bytes(candidate.encode())
        revised = prompt_profile(compiled(path).text, "codex")
    if revised.shape != baseline.shape or revised.prompt == baseline.prompt:
        raise SystemExit("Only the triage prompt may change.")
    sys.stderr.write(
        f"Compiled candidate SHA-256 {revised.source}\n"
        "Preview only. No runs, evaluation, approval or release.\n"
    )
    sys.stdout.writelines(
        unified_diff(
            original.splitlines(keepends=True),
            candidate.splitlines(keepends=True),
            "a/examples/ci-decision/graph.py",
            "b/examples/ci-decision/graph.py",
        )
    )


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--preview":
        raise SystemExit(
            "Usage: candidate.py --preview REVIEWED_GRAPH_SHA256 < hint.json"
        )
    try:
        preview(sys.argv[2])
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, CompileIncomplete, SourceRefusal, ProtectionRejected):
        raise SystemExit("Cannot verify the proposed prompt change.") from None
    except StructuredOutputValidationError:
        raise SystemExit("Use up to 64 KiB of JSON with unique keys.") from None
