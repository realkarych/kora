import asyncio
import os
import sys
from pathlib import Path

import pytest

from kora.ir.json import JsonObject
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.pi.personal import (
    PiUsageSink,
    pi_launch,
    run_gated_pi_turn,
    run_pi_turn,
)
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.evidence import EvidenceScope, TerminationReceipt
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.processes import GatedProcess, start_gated
from tests.plugins.harness.codex.test_personal import local_closure
from tests.plugins.harness.pi.test_coding_stream import coding_wire
from tests.plugins.harness.pi.test_personal import profile

_PEER = """
import os, signal, sys
assert os.path.samefile(".",sys.argv[1])
assert sys.stdin.buffer.read()==b'Output JSON schema\\n{}\\n\\nprivate'
sys.stdout.buffer.write(sys.argv[2].encode())
sys.stdout.buffer.flush()
if sys.argv[3] != "done":
    signal.pause()
"""


def _workspace(root: Path, *, mcp: bool = False) -> AgentWorkspace:
    tree = root / "tree"
    tree.mkdir()
    return AgentWorkspace(
        root=tree,
        images=(root / "image 1.png",),
        skills=(tree / "one" / "SKILL.md", tree / "two" / "SKILL.md"),
        search_path="/opt/dev/bin:/usr/bin:/bin",
        mcp=mcp,
    )


@pytest.mark.parametrize("mcp", [False, True])
def test_coding_launch_uses_private_profile_and_explicit_resources(
    tmp_path: Path, *, mcp: bool
) -> None:
    home = profile(tmp_path)
    (home / "mcp.json").write_text("{}")
    (home / "mcp.json").chmod(0o600)
    (home / "settings.json").write_text("private")
    coding = _workspace(tmp_path, mcp=mcp)
    agent = tmp_path / "agent"

    launch = pi_launch(tmp_path / "pi", home, tmp_path, workspace=coding)

    assert {v.name: v.value for v in launch.environment} == {
        "PATH": coding.search_path,
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PI_CODING_AGENT_DIR": str(agent),
    }
    assert (agent / "auth.json").readlink() == home / "auth.json"
    assert '"autoResize":false' in (agent / "settings.json").read_text()
    assert (agent / "mcp.json").is_symlink() is mcp
    assert ("--no-mcp" in launch.argv) is not mcp
    assert ("builtin:mcp" in launch.argv) is mcp
    assert {
        "--no-extensions",
        "--no-skills",
        "--append-system-prompt",
        "--no-approve",
        "--no-session",
    } <= set(launch.argv)
    assert not {"--no-tools", "--no-context-files", "--system-prompt"} & set(
        launch.argv
    )
    assert launch.argv[-6:] == (
        "--skill",
        str(coding.skills[0]),
        "--skill",
        str(coding.skills[1]),
        "--",
        f"@{coding.images[0]}",
    )


@pytest.mark.parametrize("unsafe", ["symlink", "shared", "hardlink", "public"])
def test_coding_rejects_unsafe_mcp_settings(tmp_path: Path, unsafe: str) -> None:
    home = profile(tmp_path)
    coding = _workspace(tmp_path, mcp=True)
    destination = home / "mcp.json"
    if unsafe == "symlink":
        destination.symlink_to(home / "auth.json")
    elif unsafe == "hardlink":
        destination.write_text("{}")
        destination.chmod(0o600)
        (home / "copy").hardlink_to(destination)
    else:
        destination.write_text("{}")
        destination.chmod(0o644 if unsafe == "public" else 0o640)

    with pytest.raises(PersonalTurnError, match="pi_mcp_configuration"):
        pi_launch(tmp_path / "pi", home, tmp_path, workspace=coding)

    assert not (tmp_path / "agent" / "mcp.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["turn_stop_before_start", "rpc_deadline"])
async def test_stopped_or_expired_coding_reservation_never_starts(
    tmp_path: Path, reason: str
) -> None:
    root = tmp_path.resolve()
    coding = _workspace(root)
    closure = local_closure(root)
    stop = asyncio.Event()
    if reason == "turn_stop_before_start":
        stop.set()

    with pytest.raises(PersonalTurnError, match=reason):
        await run_pi_turn(
            executable=root / "absent",
            prompt="private",
            output_schema={},
            sink=PiUsageSink(),
            deadline=0,
            stop=stop,
            closure=closure,
            worktree=coding,
        )

    assert closure.evidence is not None
    assert closure.evidence.runtime is not None
    assert closure.evidence.runtime.scope == EvidenceScope.NO_RUNNER_STARTED
    assert not list(coding.root.iterdir())


def _gate(root: Path, mode: str, workspace: AgentWorkspace) -> GatedProcess:
    launch = pi_launch(Path(sys.executable), profile(root), root, workspace=workspace)
    wire = coding_wire(image=bool(workspace.images))
    if mode != "done":
        wire = wire[: wire.index(b'{"type": "tool_execution_start"')]
    if mode == "bad":
        wire += b'{"type":"auto_retry_start"}\n'
    argv = (sys.executable, "-I", "-c", _PEER, str(workspace.root), wire.decode(), mode)
    descriptor = os.open(workspace.root, os.O_RDONLY | os.O_DIRECTORY)
    clock = SystemClock()
    try:
        return start_gated(
            launch.model_copy(update={"argv": argv}),
            new_operation_id(),
            descriptor,
            clock.monotonic_ns() + 10_000_000_000,
            clock,
            stdio_limit=FRAME_BYTES,
            separate_stdin=True,
        )
    finally:
        os.close(descriptor)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["done", "bad", "stop", "cancel"])
@pytest.mark.parametrize("scratch", [True, False])
async def test_agent_gate_releases_peer_and_retains_tool_usage(
    tmp_path: Path, mode: str, *, scratch: bool
) -> None:
    observed = asyncio.Event()

    class Sink(PiUsageSink):
        def emit(self, kind: str, data: JsonObject) -> None:
            super().emit(kind, data)
            observed.set()

    root = tmp_path.resolve()
    closure = local_closure(root)
    sink = Sink()
    stop = asyncio.Event()
    if scratch:
        workspace = AgentWorkspace.scratch(root / "workspace", "/usr/bin:/bin")
    else:
        workspace = _workspace(root)
    gate = _gate(root, mode, workspace)
    task = asyncio.create_task(
        run_gated_pi_turn(
            gate,
            prompt="private",
            output_schema={},
            sink=sink,
            deadline=asyncio.get_running_loop().time() + 10,
            stop=stop,
            closure=closure,
            mcp=False,
            images=len(workspace.images),
        )
    )

    try:
        await asyncio.wait_for(observed.wait(), timeout=10)
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode == "done":
            result = await task
            assert result.turns == 2
        else:
            if mode == "stop":
                stop.set()
            reason = "turn_stopped" if mode == "stop" else "pi_invalid_stream"
            with pytest.raises(PersonalTurnError, match=reason):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.closed
    assert gate.returncode is not None
    assert closure.evidence is not None
    if mode != "done":
        assert isinstance(closure.evidence.runtime, TerminationReceipt)
    assert sink.ledger.rows()[0].input_tokens == (10 if mode == "done" else 5)
