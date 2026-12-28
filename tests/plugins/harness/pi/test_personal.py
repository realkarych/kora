import asyncio
import os
import sys
import threading
from pathlib import Path

import pytest

from kora.plugins.harness.codex.personal import (
    FRAME_BYTES,
    PersonalClosure,
    PersonalTurnError,
)
from kora.plugins.harness.pi.personal import (
    PiUsageSink,
    pi_launch,
    run_gated_pi_turn,
    run_pi_turn,
    verified_pi_copy,
)
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.evidence import EvidenceScope, TerminationReceipt
from kora.protocols.lifetime import ProcessRegistration, new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.processes import start_gated
from tests.plugins.harness.codex.test_personal import local_closure


def profile(root: Path) -> Path:
    home = root / "profile"
    home.mkdir()
    auth = home / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    auth.chmod(0o600)
    return home


def test_pi_launch_exposes_only_pi_auth_in_a_disposable_profile(tmp_path: Path) -> None:
    home = profile(tmp_path)
    (home / "models.json").write_text("untrusted", encoding="utf-8")
    (home / "settings.json").write_text("untrusted", encoding="utf-8")
    binary = tmp_path / "pi"

    launch = pi_launch(
        binary,
        home,
        tmp_path,
        AgentWorkspace(tmp_path / "workspace", (), (), "/usr/bin:/bin", False),
    )

    agent = tmp_path / "agent"
    assert set(agent.iterdir()) == {agent / "auth.json", agent / "settings.json"}
    assert "untrusted" not in (agent / "settings.json").read_text()
    assert (agent / "auth.json").readlink() == home / "auth.json"
    assert {entry.name: entry.value for entry in launch.environment} == {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PI_CODING_AGENT_DIR": str(agent),
    }
    assert "--model" not in launch.argv
    assert "--thinking" not in launch.argv
    assert launch.argv[:5] == (
        str(binary),
        "--offline",
        "--print",
        "--mode",
        "json",
    )
    assert {arg for arg in launch.argv if arg.startswith("--no-")} == {
        "--no-session",
        "--no-approve",
        "--no-mcp",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
    }


@pytest.mark.parametrize("fault", ["symlink", "permissions", "hardlink"])
def test_refuse_unsafe_pi_credentials(tmp_path: Path, fault: str) -> None:
    home = profile(tmp_path)
    auth = home / "auth.json"
    if fault == "symlink":
        auth.rename(home / "real")
        auth.symlink_to(home / "real")
    elif fault == "permissions":
        auth.chmod(0o644)
    else:
        (home / "alias").hardlink_to(auth)

    with pytest.raises(PersonalTurnError, match="chatgpt_login_required"):
        pi_launch(
            tmp_path / "pi",
            home,
            tmp_path,
            AgentWorkspace(tmp_path / "workspace", (), (), "/usr/bin:/bin", False),
        )

    assert not (tmp_path / "agent").exists()


def test_verified_team_copy_refuses_unpinned_pi_wrapper(tmp_path: Path) -> None:
    wrapper = tmp_path / "wrapper"
    wrapper.write_text("exit 0", encoding="utf-8")
    wrapper.chmod(0o700)

    with pytest.raises(PersonalTurnError, match="binary_mismatch"):
        verified_pi_copy(wrapper, tmp_path)

    assert not os.access(tmp_path / "pi", os.X_OK)


@pytest.mark.asyncio
async def test_stopped_pi_turn_has_no_process(tmp_path: Path) -> None:
    closure = local_closure(tmp_path.resolve())
    stop = asyncio.Event()
    stop.set()

    with pytest.raises(PersonalTurnError, match="turn_stop_before_start"):
        await run_pi_turn(
            executable=tmp_path / "absent",
            prompt="private",
            output_schema={},
            sink=PiUsageSink(),
            deadline=asyncio.get_running_loop().time() + 20,
            stop=stop,
            closure=closure,
        )

    assert closure.evidence is not None
    assert closure.evidence.runtime is not None
    assert closure.evidence.runtime.scope == EvidenceScope.NO_RUNNER_STARTED


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_pi_interrupt_reaps_the_original_process(
    tmp_path: Path, cancel: bool
) -> None:
    root = tmp_path.resolve()
    home = profile(root)
    written = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class RegisteringClosure(PersonalClosure):
        def register(self, registration: ProcessRegistration) -> None:
            super().register(registration)
            loop.call_soon_threadsafe(written.set)
            assert release.wait(10)

    base = local_closure(root)
    closure = RegisteringClosure(
        registry=base.registry,
        grant=base.grant,
        history=base.history,
        attempt_id=base.attempt_id,
    )
    clock = SystemClock()
    stop = asyncio.Event()
    launch = pi_launch(
        Path(sys.executable),
        home,
        root,
        AgentWorkspace(root / "workspace", (), (), "/usr/bin:/bin", False),
    )
    program = "import signal,sys; sys.stdin.read(); signal.pause()"
    argv = (sys.executable, "-I", "-c", program)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        gate = start_gated(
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
    task = asyncio.create_task(
        run_gated_pi_turn(
            gate,
            prompt="private",
            output_schema={},
            sink=PiUsageSink(),
            stop=stop,
            deadline=asyncio.get_running_loop().time() + 20,
            closure=closure,
        )
    )

    try:
        await asyncio.wait_for(written.wait(), timeout=10)
        if cancel:
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            stop.set()
            release.set()
            with pytest.raises(PersonalTurnError, match="turn_stop"):
                await task
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.closed
    assert gate.returncode is not None
    assert closure.evidence is not None
    assert isinstance(closure.evidence.runtime, TerminationReceipt)
    assert closure.evidence.runtime.scope == EvidenceScope.LEADER_GROUP
