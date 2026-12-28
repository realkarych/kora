import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.client.documents import read_graph_deployment
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.inbox import inbox_step
from kora.ir.json import JsonObject
from kora.ir.structured_json import decode_json
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.cli.test_flaky_test_example import EXAMPLE, FAILURE, check
from tests.engine.graph_output_cases import child

SCRIPT = EXAMPLE / "verifier.py"
WAIT = (EXAMPLE / "wait.json").read_text()
SLEEP = (EXAMPLE / "sleep.json").read_text()
GUARD = """
import os
import runpy
import socket
import sys

def audit(event, args):
    if event == "socket.__new__" and args[1] != socket.AF_UNIX:
        raise AssertionError(event)
    if event == "open" and args[2] & (
        os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    ):
        raise AssertionError(event)
    if event.startswith(("socket.connect", "socket.getaddrinfo", "subprocess.",
                         "os.exec", "os.posix_spawn", "os.system", "sqlite3.")):
        raise AssertionError(event)

sys.addaudithook(audit)
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


def cli(
    home: Path, *args: str, script: Path = SCRIPT
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-B", script, *args],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        capture_output=True,
        check=False,
        timeout=10,
    )


def line(request: JsonObject) -> bytes:
    return (
        json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    )


@dataclass(frozen=True)
class Server:
    path: Path
    digest: str
    original: str

    def request(self, proposal: str | None, **changes: str) -> JsonObject:
        return {
            "version": 1,
            "nonce": os.urandom(16).hex(),
            "check_sha256": self.digest,
            "original": self.original,
            "proposal": proposal,
            **changes,
        }

    def send(self, raw: bytes, *, eof: bool = False) -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(5)
            peer.connect(str(self.path))
            peer.sendall(raw)
            if eof:
                peer.shutdown(socket.SHUT_WR)
            with peer.makefile("rb") as stream:
                return stream.read(512 * 1024 + 1)

    def submit(self, proposal: str | None, **changes: str) -> JsonObject:
        request = self.request(proposal, **changes)
        raw = self.send(line(request))
        answer = decode_json(raw)
        assert isinstance(answer, dict)
        assert line(answer) == raw
        assert answer.keys() == {
            "version",
            "nonce",
            "check_sha256",
            "original_sha256",
            "proposal_sha256",
            "status",
            "replacement",
            "report",
        }
        assert type(answer["version"]) is int
        assert answer["version"] == 1
        assert answer["nonce"] == request["nonce"]
        assert answer["check_sha256"] == self.digest
        source = changes.get("original", self.original)
        assert answer["original_sha256"] == sha256(source.encode()).hexdigest()
        assert answer["proposal_sha256"] == (
            sha256(proposal.encode()).hexdigest() if proposal is not None else None
        )
        report = answer["report"]
        assert isinstance(report, str)
        assert 0 < len(report.encode()) <= 2048
        if answer["status"] != "verified":
            assert answer["replacement"] is None
        return answer


@contextmanager
def running(
    path: Path, *, audited: bool = False, script: Path = SCRIPT
) -> Generator[subprocess.Popen[bytes], None, None]:
    guard = ["-c", GUARD] if audited else []
    with subprocess.Popen(
        [sys.executable, "-I", "-B", *guard, script, "--socket", path],
        cwd=path.parent,
        env={"HOME": str(path.parent), "PATH": ""},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], 10)[0]
            assert process.stdout.readline() == b"ready\n"
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                output, error = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
            assert process.returncode == 0, error
            assert output == error == b""


@pytest.fixture(scope="module")
def verifier() -> Iterator[Server]:
    with TemporaryDirectory() as directory:
        home = Path(directory)
        path = home / "check.sock"
        (home / "check.py").write_text('raise AssertionError("unexpected import")')
        digest = cli(home, "--digest")
        original = cli(home, "--original")
        assert digest.returncode == original.returncode == 0
        assert digest.stderr == original.stderr == b""
        with running(path, audited=True):
            yield Server(path, digest.stdout.decode().strip(), original.stdout.decode())
        assert not path.exists()


def test_original_and_digest_cover_the_trusted_checker(tmp_path: Path) -> None:
    code, params = check(tmp_path, b"", "--params")
    scripts = [SCRIPT, EXAMPLE / "check.py"]
    for script in scripts:
        shutil.copyfile(script, tmp_path / script.name)
    copied = tmp_path / SCRIPT.name

    original = cli(tmp_path, "--original")
    digest = cli(tmp_path, "--digest")
    other = cli(tmp_path, "--digest", script=copied)
    changed: list[bytes] = []
    for script in scripts:
        target = tmp_path / script.name
        target.write_bytes(script.read_bytes() + b"\n")
        changed.append(cli(tmp_path, "--digest", script=copied).stdout)
        target.write_bytes(script.read_bytes())

    assert code == 0
    assert original.stdout.decode() == params["snippet"]
    assert original.stdout.endswith(b"\n")
    assert b"\r" not in original.stdout
    assert re.fullmatch(rb"[a-f0-9]{64}\n", digest.stdout)
    assert digest.stdout == other.stdout
    assert len({digest.stdout, *changed}) == 3
    assert all(re.fullmatch(rb"[a-f0-9]{64}\n", item) for item in changed)


def test_reproduce_then_verify_preserves_the_exact_assertion(verifier: Server) -> None:
    expected = verifier.original.replace(
        "    banner =", "    order.wait_for_update(timeout=4)\n    banner ="
    )

    baseline = verifier.submit(None)
    accepted = verifier.submit(WAIT)
    repeated = verifier.submit(WAIT.strip())

    assert stat.S_IMODE(verifier.path.stat().st_mode) == 0o600
    assert baseline["status"] == "reproduced"
    assert FAILURE in str(baseline["report"])
    assert accepted["status"] == repeated["status"] == "verified"
    assert accepted["replacement"] == repeated["replacement"] == expected
    assert accepted["proposal_sha256"] != repeated["proposal_sha256"]
    assert "timeout at 4s" in str(accepted["report"])
    assert "Stale banner produced " + FAILURE in str(accepted["report"])


@pytest.mark.parametrize(
    "proposal", [SLEEP, SLEEP.replace("2", "4"), WAIT.replace("4", "3")]
)
def test_rejected_trials_match_offline_checker(
    verifier: Server, proposal: str, tmp_path: Path
) -> None:
    code, result = check(tmp_path, proposal.encode())
    reasons = result["reasons"]
    assert isinstance(reasons, list)

    answer = verifier.submit(proposal)

    assert code == 1
    assert answer["status"] == result["status"] == "rejected"
    for reason in reasons:
        assert isinstance(reason, str)
        assert reason.replace("_", " ") in str(answer["report"])


def test_source_is_exact_and_never_executed(verifier: Server) -> None:
    changed = verifier.original.replace("!=", "==")
    extra = 'raise RuntimeError("private")\n' + verifier.original

    baseline = verifier.submit(None, original=extra)
    altered = verifier.submit(WAIT, original=changed)
    crlf = verifier.submit(WAIT, original=verifier.original.replace("\n", "\r\n"))
    large = verifier.submit(WAIT, original="é" * 32769)

    assert baseline["status"] == "not_reproduced"
    assert "private" not in str(baseline)
    assert altered["status"] == crlf["status"] == large["status"] == "rejected"


@pytest.mark.parametrize(
    "proposal",
    [
        'raise RuntimeError("private")',
        WAIT.replace("test_checkout.py", "private.py"),
        WAIT.replace('"seconds":4', '"seconds":1,"seconds":4'),
        WAIT.replace('"seconds":4', '"seconds":true'),
        WAIT.replace("}", ',"replacement":"private"}'),
        WAIT.ljust(513),
    ],
)
def test_bad_proposal_never_returns_source(verifier: Server, proposal: str) -> None:
    original = verifier.original

    answer = verifier.submit(proposal, original=original)

    assert answer["status"] == "rejected"
    assert "private" not in str(answer)
    assert original not in str(answer["report"])


def test_wrong_digest_cannot_verify(verifier: Server) -> None:
    stale = "0" * 64

    answer = verifier.submit(WAIT, check_sha256=stale)

    assert answer["status"] == "rejected"


def test_malformed_connections_do_not_break_later_checks(verifier: Server) -> None:
    valid = line(verifier.request(WAIT))
    invalid = [
        b"\xff\n",
        b"{}\n",
        valid.replace(b'"version":1', b'"version":true'),
        valid.replace(b'"version":1', b'"version":1,"version":1'),
        valid.replace(b'"version":1', b'"version":1,"unknown":"private"'),
        line(verifier.request(WAIT, nonce="A" * 32)),
        line(verifier.request(WAIT, nonce="1" * 31)),
        valid.replace(b"\n", b"\r\n"),
    ]

    closed = [verifier.send(raw) for raw in invalid]
    truncated = verifier.send(valid[:-1], eof=True)
    overlong = verifier.send(b" " * (512 * 1024))
    recovered = verifier.submit(WAIT)

    assert closed == [b""] * len(invalid)
    assert truncated == overlong == b""
    assert recovered["status"] == "verified"


def test_refuses_public_directory_and_existing_path(tmp_path: Path) -> None:
    socket_path = tmp_path / "private.sock"
    tmp_path.chmod(0o755)

    public = cli(tmp_path, "--socket", str(socket_path))
    tmp_path.chmod(0o700)
    socket_path.write_text("untouched")
    existing = cli(tmp_path, "--socket", str(socket_path))

    assert public.returncode == existing.returncode == 1
    assert socket_path.read_text() == "untouched"
    assert b"private.sock" not in public.stderr + existing.stderr
    assert b"Traceback" not in public.stderr + existing.stderr


def test_stop_with_partial_request_preserves_replaced_socket() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "check.sock"
        with running(path) as process, socket.socket(socket.AF_UNIX) as peer:
            peer.connect(str(path))
            peer.sendall(b"{")
            path.unlink()
            path.write_text("keep")

            process.send_signal(signal.SIGINT)
            code = process.wait(timeout=5)

        assert code == 0
        assert path.read_text() == "keep"


def test_team_review_only_adds_an_inbox_to_the_same_proposal() -> None:
    original = compile_graph(EXAMPLE / "graph.py")
    review = compile_graph(EXAMPLE / "review.py")
    assert isinstance(original, CompiledGraph)
    assert isinstance(review, CompiledGraph)
    team = DeploymentSelection("codex", UNENFORCED, team_agent=True)
    document = GraphDocument.model_validate(review.document)
    before = child(original.document, "graph")
    after = child(review.document, "graph")
    nodes = child(after, "nodes")

    admission = check_deployment_document(document, team, DEFAULT_POLICY)
    step = inbox_step(nodes)

    assert admission.deployable
    assert after["id"] != before["id"]
    assert after["params"] == before["params"]
    assert after["triggers"] == [{"kind": "manual"}]
    assert nodes.keys() == {"propose", "review"}
    assert nodes["propose"] == child(before, "nodes", "propose")
    assert step is not None
    assert step.agent == "propose"
    assert step.name == "review"
    assert step.question == (
        "Would you accept this checkout fix? Review the proposed change and "
        "any attached evidence. This decision sends nothing to GitHub."
    )


def test_docker_export_changes_only_the_team_runtime(tmp_path: Path) -> None:
    compiled = compile_graph(EXAMPLE / "review.py")
    assert isinstance(compiled, CompiledGraph)
    local = GraphDocument.model_validate(compiled.document)
    expected = compiled.document
    child(expected, "runtime")["runtime"] = "docker"
    local_team = DeploymentSelection("codex", UNENFORCED, team_agent=True)
    docker_team = DeploymentSelection(
        "codex", UNENFORCED, team_agent=True, runtime_name="docker"
    )
    path = tmp_path / "review.docker.json"

    exported = cli(tmp_path, script=EXAMPLE / "export_docker.py")
    path.write_bytes(exported.stdout)
    deployment = read_graph_deployment(path)
    docker = GraphDocument.model_validate(deployment.request.ir)

    assert exported.returncode == 0, exported.stderr
    assert exported.stderr == b""
    assert decode_json(exported.stdout) == expected
    assert deployment.request.graph == "review_checkout_repair"
    assert local.runtime.runtime == "local"
    assert check_deployment_document(docker, docker_team, DEFAULT_POLICY).deployable
    assert not check_deployment_document(docker, local_team, DEFAULT_POLICY).deployable
    assert not check_deployment_document(local, docker_team, DEFAULT_POLICY).deployable


def test_docker_export_fails_closed_on_invalid_source(tmp_path: Path) -> None:
    script = tmp_path / "export_docker.py"
    shutil.copyfile(EXAMPLE / script.name, script)
    (tmp_path / "review.py").write_text('raise RuntimeError("private")')

    exported = cli(tmp_path, script=script)

    assert exported.returncode == 1
    assert exported.stdout == b""
    assert exported.stderr == b"Cannot compile review.py.\n"
