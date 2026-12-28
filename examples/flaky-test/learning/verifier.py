import json
import sys
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory

from pydantic import MISSING

from kora.errors import CompileIncomplete, SourceRefusal
from kora.graph import CompileFindings, compile_graph
from kora.graph.source import read_source
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.structured_json import StructuredOutputValidationError, decode_json
from kora.ir.topology import AgentNode

HERE = Path(__file__).resolve().parent
TARGET = "examples/flaky-test/review.py"
BASE = "7dd11b56974173044400da7a6ab9754bc2377dff8ad74ec96b12d825564505ab"


Outcome = tuple[str, str, str | None]
Evaluate = Callable[[str, bytes | None], Outcome]
shared = run_path(str(HERE.parent / "verifier.py"))
serve: Callable[[list[str], str, str, Evaluate], None] = shared["main"]
checkout: Evaluate = shared["evaluate"]
check_digest: Callable[[], str] = shared["check_digest"]
fixture: str = shared["check"].ORIGINAL
verdict: Callable[[str, str, str | None], Outcome] = shared["Verdict"]


def corrected(source: str) -> str:
    return source.replace(
        'action: Literal["sleep", "wait_for_update"]',
        'action: Literal["wait_for_update"]',
    ).replace(
        "sleep always delays the read. wait_for_update returns on the order update or",
        "Use only wait_for_update. It returns on the order update or",
    )


def schema(path: Path) -> JsonObject:
    compiled = compile_graph(path)
    if isinstance(compiled, CompileFindings):
        raise SystemExit("Cannot compile the checkout graph.")
    node = GraphDocument.model_validate(compiled.document).graph.nodes.get("propose")
    if not isinstance(node, AgentNode) or node.config.output_schema is MISSING:
        raise SystemExit("Expected a typed checkout proposal.")
    return dict(node.config.output_schema)


def controls(output: JsonObject, *, narrowed: bool) -> str | None:
    domain = SchemaDomain.OUTPUT
    source = {
        "documents": [{"name": None, "schema": output}],
        "constraints": [0],
        "metadata": None,
    }
    policy = {"policy": domain.value, "parameters": domain_limits(domain)}
    rows: list[str] = []
    for action in ("sleep", "wait_for_update"):
        for seconds in range(1, 5):
            value = {
                "file": "tests/test_checkout.py",
                "action": action,
                "seconds": seconds,
            }
            outcome = validate_standard_schema(value, source, domain, policy).outcome
            blocked = narrowed and action == "sleep"
            if outcome != ("invalid" if blocked else "valid"):
                return None
            label = f"{action}({seconds})"
            if blocked:
                rows.append(f"{label} blocked by schema")
                continue
            status, _, _ = checkout(fixture, json.dumps(value).encode())
            if action == "sleep" or seconds < 4:
                if status != "rejected":
                    return None
                reason = "fixed delay" if action == "sleep" else "late update"
                rows.append(f"{label} allowed, rejected by checker ({reason})")
            elif status != "verified":
                return None
            else:
                rows.append(
                    f"{label} passed at 0/1/3/4s, missing update timed out at 4s, "
                    "stale banner failed the original assertion"
                )
    return ". ".join(rows) + "."


def start() -> None:
    original = read_source(HERE.parent / "review.py")
    if sha256(original).hexdigest() != BASE:
        raise SystemExit("Expected the reviewed checkout graph.")
    source = original.decode()
    candidate = corrected(source)
    digest = sha256(bytes.fromhex(check_digest()))
    for data in (
        read_source(Path(__file__)),
        read_source(HERE / "review.py"),
        original,
    ):
        digest.update(sha256(data).digest())
    with TemporaryDirectory() as directory:
        path = Path(directory) / "review.py"
        path.write_bytes(original)
        before = schema(path)
        path.write_bytes(candidate.encode())
        after = schema(path)

    def assess(text: str, raw: bytes | None) -> Outcome:
        if text != source:
            return verdict(
                "not_reproduced" if raw is None else "rejected",
                "The checkout graph differs from the reviewed source.",
                None,
            )
        status, _, _ = checkout(fixture, None)
        baseline = controls(before, narrowed=False)
        if status != "reproduced" or baseline is None:
            return verdict(
                "not_reproduced", "Cannot confirm the original failure.", None
            )
        if raw is None:
            return verdict("reproduced", "Original. " + baseline, None)
        try:
            edit = decode_json(raw, max_bytes=512)
        except StructuredOutputValidationError:
            return verdict("rejected", "Invalid correction.", None)
        if edit != {"file": TARGET, "action": "require_wait_for_update"}:
            return verdict("rejected", "Abstained or unsupported correction.", None)
        revised = controls(after, narrowed=True)
        if revised is None:
            return verdict("rejected", "A candidate schema or control failed.", None)
        return verdict(
            "verified",
            f"Original. {baseline} Candidate. {revised} No model ran in this check.",
            candidate,
        )

    serve(sys.argv[1:], source, digest.hexdigest(), assess)


if __name__ == "__main__":
    try:
        start()
    except KeyboardInterrupt:
        sys.exit(0)
    except (CompileIncomplete, SourceRefusal, OSError):
        raise SystemExit("Cannot verify the checkout graph change.") from None
