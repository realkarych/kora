import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from kora.ir.structured_json import MAX_JSON_BYTES
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc
from kora.plugins.harness.codex.app_server_turn import (
    TurnError,
    TurnFailure,
    observe_app_server_turn,
)
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.team import TeamTurnRefused
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.harness.pi.team import team_turn
from kora.plugins.runtime.local.team_codex import (
    MARKER,
    MODEL,
    Exchange,
    IsolatedTeam,
    OfflineEndpoint,
    Sweep,
    TeamClosure,
    TeamRequest,
)
from kora.protocols.agent_session_snapshot import checked_structured_output
from kora.protocols.evidence import EvidenceScope, TerminationReceipt
from kora.protocols.harness import SessionResult
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    ProcessRegistration,
    new_operation_id,
)
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.runner.processes import GatedProcess
from tests.api.support import storage_dir
from tests.plugins.harness.codex.wire_fixture import future_deadline, wire
from tests.protocols.runtime_documents import grant, grant_snapshot
from tests.support.local_peers import identity_of

__all__ = ["storage_dir"]


def stream(fault: str) -> bytes:
    user = {"role": "user", "content": "Classify"}
    assistant = {
        "role": "assistant",
        "api": "openai-responses",
        "provider": "kora-team",
        "model": MODEL,
    }
    final = {
        **assistant,
        "content": [{"type": "text", "text": '{"ok":true}'}],
        "stopReason": "stop",
        "rawStopReason": "completed",
        "usage": {
            "input": 100,
            "output": 10,
            "cacheRead": 0,
            "cacheWrite": 0,
            "reasoning": 0,
            "totalTokens": 110,
        },
    }
    if fault == "personal":
        final.update(provider="openai-codex", api="openai-codex-responses")
    elif fault == "reroute":
        final["responseModel"] = "another-model"
    elif fault == "limit":
        final["content"] = [{"type": "text", "text": "{}" + " " * MAX_JSON_BYTES}]
    elif fault in ("malformed", "array"):
        text = "invalid" if fault == "malformed" else "[]"
        final["content"] = [{"type": "text", "text": text}]
    elif fault == "tool":
        final["content"] = [{"type": "toolCall", "name": "read"}]
    events: list[dict[str, object]] = [
        {"type": "session", "version": 3},
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_start", "message": user},
        {"type": "message_end", "message": user},
        {
            "type": "message_start",
            "message": {**assistant, "stopReason": "pending", "content": []},
        },
        {"type": "message_end", "message": final},
        {"type": "turn_end", "message": final, "toolResults": []},
        {"type": "agent_end", "messages": [user, final], "willRetry": False},
        {"type": "agent_settled", "aborted": False},
    ]
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["ok", "personal", "reroute", "tool", "stop", "malformed", "array"],
)
async def test_pi_dispatch_and_team_stream(fault: str) -> None:
    stop = asyncio.Event()
    authorized = asyncio.Event()

    async def authorize() -> None:
        assert not authorized.is_set()
        authorized.set()

    async with wire() as connection:
        task = connection.start(
            team_turn(
                connection.reader,
                connection.writer,
                prompt="Classify",
                schema={"type": "object"},
                deadline=future_deadline(),
                stop=stop,
                confirm=lambda: True,
                authorize=authorize,
            )
        )
        payload = await connection.peer_reader.read()
        if fault == "stop":
            stop.set()
        else:
            await connection.send(stream(fault))
            connection.peer_writer.write_eof()

        assert authorized.is_set()
        assert payload == b'Output JSON schema\n{"type":"object"}\n\nClassify'
        if fault in ("personal", "reroute", "tool", "stop"):
            with pytest.raises(
                TeamTurnRefused if fault == "stop" else PersonalTurnError
            ):
                await task
            return
        result = await task
        assert result.harness == "pi"
        assert result.installed_version == PI_SUITE_VERSION
        assert result.billing_class == "api_key"
        (row,) = result.usage
        assert row.billing_class == "api_key"
        assert row.model == MODEL
        assert row.input_tokens == 100
        assert row.output_tokens == 10
        if fault == "ok":
            assert checked_structured_output(result).value == {"ok": True}
        else:
            assert result.output is None
            assert result.output_diagnostic == "output_invalid_json"


@pytest.mark.asyncio
async def test_oversized_team_answer_keeps_usage_with_native_frame_limit() -> None:
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    reader.feed_data(stream("limit"))
    reader.feed_eof()
    authorized = asyncio.Event()

    async def authorize() -> None:
        authorized.set()

    async with wire() as connection:
        result = await team_turn(
            reader,
            connection.writer,
            prompt="Classify",
            schema={"type": "object"},
            deadline=future_deadline(),
            stop=asyncio.Event(),
            confirm=lambda: True,
            authorize=authorize,
        )

    assert authorized.is_set()
    assert result.output is None
    assert result.output_diagnostic == "output_text_limit"
    assert result.usage[0].output_tokens == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["startup", "revoked", "replaced", "stop"])
async def test_pi_never_writes_before_a_current_authorization(fault: str) -> None:
    stop = asyncio.Event()
    entered = asyncio.Event()
    release = asyncio.Event()
    current = fault != "startup"

    async def authorize() -> None:
        entered.set()
        await release.wait()
        if fault == "revoked":
            raise TeamTurnRefused()

    async with wire() as connection:
        task = connection.start(
            team_turn(
                connection.reader,
                connection.writer,
                prompt="Must not leave",
                schema={"type": "object"},
                deadline=future_deadline(),
                stop=stop,
                confirm=lambda: current,
                authorize=authorize,
            )
        )
        if fault != "startup":
            await entered.wait()
            if fault == "replaced":
                current = False
            elif fault == "stop":
                stop.set()
        release.set()
        with pytest.raises(TeamTurnRefused):
            await task
        connection.writer.write_eof()

        assert entered.is_set() == (fault != "startup")
        assert await connection.peer_reader.read() == b""


def reserved_closure(storage_dir: Path) -> TeamClosure:
    binding = grant(1, process=identity_of(os.getpid()))
    history = GrantHistorySnapshot.model_validate(grant_snapshot([binding]))
    closure = TeamClosure(
        registry=storage_dir / "registry",
        grant=GrantBinding.model_validate(binding),
        history=history,
        attempt_id=history.attempt_id,
        sweep=Sweep(new_operation_id(), {}),
    )
    closure.reserve()
    return closure


def child_launch(marker: str, program: str) -> ProcessLaunch:
    return ProcessLaunch(
        executable=sys.executable,
        argv=(sys.executable, "-I", "-c", program),
        environment=(EnvironmentVariable(name=MARKER, value=marker),),
        working_directory_resource_id=new_operation_id(),
        stdin=None,
        stdout=None,
        stderr=None,
        domain=ProcessDomain.DETACHED,
    )


class ExitOnDisconnect(IsolatedTeam):
    def prepare(
        self,
        data: Path,
        peer: OfflineEndpoint,
        credential: str,
        marker: str,
        request: TeamRequest,
    ) -> tuple[ProcessLaunch, Exchange]:
        program = "import os,sys; os.write(1,b'R'); os.read(0,1); sys.exit(1)"
        launch = child_launch(marker, program)

        async def exchange(gate: GatedProcess) -> SessionResult:
            reader, _ = gate.borrow_stdio()
            assert await reader.readexactly(1) == b"R"
            await request.authorize()
            await reader.read(1)
            raise AssertionError("unexpected child output")

        return launch, exchange


@pytest.mark.asyncio
async def test_cancellation_survives_a_confirmed_nonzero_exit(
    storage_dir: Path,
) -> None:
    entered = asyncio.Event()
    closed = asyncio.Event()

    @asynccontextmanager
    async def responses(credential: str) -> AsyncGenerator[OfflineEndpoint]:
        try:
            yield OfflineEndpoint(8081, asyncio.Event())
        finally:
            closed.set()

    async def authorize() -> None:
        entered.set()

    closure = reserved_closure(storage_dir)
    runtime = ExitOnDisconnect(storage_dir / "child", responses, SystemClock())

    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        task = group.create_task(
            runtime.turn(
                "unused",
                {},
                deadline=asyncio.get_running_loop().time() + 15,
                stop=asyncio.Event(),
                confirm=lambda: True,
                authorize=authorize,
                closure=closure,
            )
        )
        await entered.wait()
        task.cancel()
    (record,) = closure.registry.glob("*.process.v1.json")
    leader = ProcessRegistration.model_validate_json(record.read_bytes()).process

    assert task.cancelled()
    assert closed.is_set()
    assert not runtime.unresolved
    assert list(storage_dir.iterdir()) == [closure.registry]
    assert NativeIdentityReader().read(leader.pid).state is IdentityState.ABSENT
    assert closure.sweep.confirmed
    assert closure.evidence is not None
    assert closure.evidence.runtime is not None
    assert closure.evidence.runtime.scope is EvidenceScope.LEADER_GROUP_ENV_SWEEP


class StalledTurnStart(IsolatedTeam):
    gate: GatedProcess | None = None

    def prepare(
        self,
        data: Path,
        peer: OfflineEndpoint,
        credential: str,
        marker: str,
        request: TeamRequest,
    ) -> tuple[ProcessLaunch, Exchange]:
        program = """
import json, signal, sys
assert json.loads(sys.stdin.readline())["method"] == "turn/start"
print(json.dumps({"method": "turn/started"}), flush=True)
signal.pause()
"""

        async def exchange(gate: GatedProcess) -> SessionResult:
            self.gate = gate
            rpc = AppServerRpc(
                *gate.borrow_stdio(),
                clock=asyncio.get_running_loop().time,
                next_request_id=lambda: 1,
                max_frame_bytes=FRAME_BYTES,
                max_messages=8,
            )
            await observe_app_server_turn(
                rpc,
                thread_id="thread",
                prompt=request.prompt,
                deadline=request.deadline,
                stop=request.stop,
                before_start_write=request.authorize,
                observe=lambda _notice: request.stop.set(),
            )
            raise AssertionError("unacknowledged turn completed")

        return child_launch(marker, program), exchange


@pytest.mark.asyncio
async def test_team_stop_before_start_retires_the_stalled_child(
    storage_dir: Path,
) -> None:
    stop = asyncio.Event()
    authorized = asyncio.Event()

    @asynccontextmanager
    async def responses(credential: str) -> AsyncGenerator[OfflineEndpoint]:
        yield OfflineEndpoint(8081, asyncio.Event())

    async def authorize() -> None:
        authorized.set()

    closure = reserved_closure(storage_dir)
    runtime = StalledTurnStart(storage_dir / "child", responses, SystemClock())

    async with asyncio.timeout(20):
        with pytest.raises(TurnError) as stopped:
            await runtime.turn(
                "Classify",
                {},
                deadline=asyncio.get_running_loop().time() + 900,
                stop=stop,
                confirm=lambda: True,
                authorize=authorize,
                closure=closure,
            )

    assert authorized.is_set()
    assert stop.is_set()
    assert stopped.value.reason is TurnFailure.STOP_BEFORE_START
    gate = runtime.gate
    assert gate is not None
    assert gate.closed
    assert gate.returncode == -signal.SIGKILL
    assert gate.registration is not None
    leader = gate.registration.process
    assert NativeIdentityReader().read(leader.pid).state is IdentityState.ABSENT
    assert closure.sweep.confirmed
    assert closure.evidence is not None
    assert isinstance(closure.evidence.runtime, TerminationReceipt)
    assert closure.evidence.runtime.scope is EvidenceScope.LEADER_GROUP_ENV_SWEEP
    assert not runtime.unresolved
    assert list(storage_dir.iterdir()) == [closure.registry]
