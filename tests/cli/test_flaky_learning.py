import json
import select
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.inbox import inbox_step
from kora.ir.json import JsonObject
from kora.ir.standard_schema_policy import SchemaDomain
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.structured_json import decode_json
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.cli.test_flaky_test_example import EXAMPLE
from tests.cli.test_flaky_verifier import SCRIPT, SLEEP, WAIT, Server, cli
from tests.engine.graph_output_cases import child
from tests.ir.standard_schema_cases import binding, source

LEARNING = EXAMPLE / "learning"
CHECK = LEARNING / "verifier.py"
PROPOSAL = {
    "file": "examples/flaky-test/review.py",
    "action": "require_wait_for_update",
}


def test_only_confirmed_case_and_bounded_suggestion_reach_review(
    tmp_path: Path,
) -> None:
    compiled = compile_graph(LEARNING / "review.py")
    assert isinstance(compiled, CompiledGraph)
    expected = compiled.document
    child(expected, "runtime")["runtime"] = "docker"
    graph = child(expected, "graph")
    nodes = child(graph, "nodes")
    schema = child(nodes, "propose", "config", "output_schema")
    params = SchemaDomain.PARAMETERS
    team = DeploymentSelection(
        "codex", UNENFORCED, team_agent=True, runtime_name="docker"
    )

    exported = cli(tmp_path, "--learning", script=EXAMPLE / "export_docker.py")
    document = GraphDocument.model_validate_json(exported.stdout)
    requests = [
        validate_standard_schema(
            value, source(graph["params"]), params, binding(params)
        )
        for value in (
            {"confirmed_case": "checkout_sleep_2"},
            {},
            {"confirmed_case": "unconfirmed"},
        )
    ]
    edits = [
        validate_standard_schema(value, source(schema), SchemaDomain.OUTPUT, binding())
        for value in (
            PROPOSAL,
            {**PROPOSAL, "action": "abstain"},
            {**PROPOSAL, "file": "check.py"},
            {**PROPOSAL, "patch": "change the checker"},
        )
    ]

    assert decode_json(exported.stdout) == expected
    assert check_deployment_document(document, team, DEFAULT_POLICY).deployable
    assert graph["id"] == "review_checkout_learning"
    assert graph["triggers"] == [{"kind": "manual"}]
    assert nodes.keys() == {"propose", "review"}
    assert inbox_step(nodes) is not None
    assert [item.outcome for item in requests] == ["valid", "invalid", "invalid"]
    assert [item.outcome for item in edits] == ["valid", "valid", "invalid", "invalid"]


def test_learning_socket_checks_both_graphs_before_returning_an_edit(
    tmp_path: Path,
) -> None:
    original = cli(tmp_path, "--original", script=CHECK).stdout
    digest = cli(tmp_path, "--digest", script=CHECK).stdout.decode().strip()
    repair_digest = cli(tmp_path, "--digest", script=SCRIPT).stdout.decode().strip()
    raw = json.dumps(PROPOSAL)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "learning.sock"
        server = Server(path, digest, original.decode())
        with subprocess.Popen(
            [sys.executable, "-I", "-B", CHECK, "--socket", path],
            cwd=tmp_path,
            env={"HOME": str(tmp_path), "PATH": ""},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                assert process.stdout is not None
                assert select.select([process.stdout], [], [], 10)[0]
                assert process.stdout.readline() == b"ready\n"

                baseline = server.submit(None)
                refused = [
                    server.submit(raw, check_sha256=repair_digest),
                    server.submit(raw, original=server.original + "\n"),
                    server.submit(json.dumps({**PROPOSAL, "action": "abstain"})),
                    server.submit(json.dumps({**PROPOSAL, "file": "check.py"})),
                    server.submit(json.dumps({**PROPOSAL, "diff": "private"})),
                    server.submit(raw.replace("{", '{"action":"abstain",')),
                ]
                result = server.submit(raw)
            finally:
                process.terminate()
                stdout, stderr = process.communicate(timeout=5)

        assert process.returncode == 0
        assert stdout == stderr == b""
        assert not path.exists()
    assert original == (EXAMPLE / "review.py").read_bytes()
    assert digest != repair_digest
    assert baseline["status"] == "reproduced"
    assert all(item["status"] == "rejected" for item in refused)
    assert "private" not in str(refused)
    assert result["status"] == "verified"
    report = result["report"]
    assert isinstance(report, str)
    before, after = report.split("Candidate.")
    assert "sleep(2) allowed, rejected by checker" in before
    assert "sleep(2) blocked by schema" in after
    for side in (before, after):
        assert "wait_for_update(3) allowed, rejected by checker" in side
        assert "wait_for_update(4) passed at 0/1/3/4s" in side
        assert "missing update timed out at 4s" in side
        assert "stale banner failed the original assertion" in side
    replacement = result["replacement"]
    assert isinstance(replacement, str)
    assert_only_reviewed_changes(tmp_path, original, replacement)


def assert_only_reviewed_changes(
    tmp_path: Path, original: bytes, replacement: str
) -> None:
    path = tmp_path / "review.py"
    path.write_bytes(replacement.encode())
    before = compile_graph(EXAMPLE / "review.py")
    after = compile_graph(path)
    assert isinstance(before, CompiledGraph)
    assert isinstance(after, CompiledGraph)
    expected: JsonObject = before.document
    config = child(expected, "graph", "nodes", "propose", "config")
    action = child(config, "output_schema", "properties", "action")
    assert action.pop("enum") == ["sleep", "wait_for_update"]
    action["const"] = "wait_for_update"
    prompt = config["prompt"]
    assert isinstance(prompt, str)
    config["prompt"] = prompt.replace(
        "sleep always delays the read. wait_for_update returns on the order update or",
        "Use only wait_for_update. It returns on the order update or",
    )
    child(expected, "meta")["source_digest"] = (
        "sha256:" + sha256(path.read_bytes()).hexdigest()
    )

    outcomes = [
        validate_standard_schema(
            decode_json(raw.encode()),
            source(
                child(
                    compiled.document,
                    "graph",
                    "nodes",
                    "propose",
                    "config",
                    "output_schema",
                )
            ),
            SchemaDomain.OUTPUT,
            binding(),
        ).outcome
        for compiled in (before, after)
        for raw in (SLEEP, WAIT)
    ]

    assert outcomes == ["valid", "valid", "invalid", "valid"]
    assert after.document == expected
    assert original == (EXAMPLE / "review.py").read_bytes()
