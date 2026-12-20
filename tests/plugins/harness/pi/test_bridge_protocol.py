import asyncio
import json
import socket
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.common import kora_capture as kora_capture
from kora.plugins.harness.pi.bridge_protocol import (
    MAX_FRAME_BYTES,
    MAX_HISTORY_BYTES,
    MAX_PROMPT_BYTES,
    MAX_USAGE_BYTES,
    BridgeChannel,
    BridgeRefused,
    BridgeReportedFailure,
    FileHistory,
)
from kora.plugins.harness.pi.file_call import PiFileCalls
from kora.plugins.harness.pi.mcp_witness_call import PiMcpWitnessCall
from kora.plugins.harness.pi.shell_call import PiShellCall
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.protocols.common import FileStopBinding
from kora.protocols.deadlines import ClockSample
from kora.protocols.policy import PolicyDecision, PolicyLayers, ToolCallRequest
from kora.protocols.secret_value import SecretValue
from kora.runner.calls import CallScope
from kora.runner.process_stdio import StdioReader
from tests.plugins.policy.policy_support import layers, workspace

NONCE = "0123456789abcdef0123456789abcdef"
MODEL = "claude-sonnet-5-5"
ORIGIN = "https://api.anthropic.com"
TIME_1 = "2026-12-19T12:00:00.000Z"


class _MutableClock:
    def __init__(self, now_ns: int = 1_000_000_000) -> None:
        self.now_ns = now_ns

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic_ns(self) -> int:
        return self.now_ns

    def sample(self) -> ClockSample:
        return ClockSample(wall=self.now(), monotonic_ns=self.now_ns)

    async def sleep_until(self, deadline_ns: int) -> None:
        while self.now_ns < deadline_ns:
            await asyncio.sleep(0)


@dataclass
class _Pair:
    channel: BridgeChannel
    peer_reader: asyncio.StreamReader
    peer_writer: asyncio.StreamWriter
    clock: _MutableClock
    revoked: list[bool]


def _encode(payload: Mapping[str, object]) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    )


async def _read_peer_command(
    reader: asyncio.StreamReader,
) -> tuple[dict[str, object], str]:
    raw_command = await reader.readline()
    raw_activate = await reader.readline()
    command = json.loads(raw_command)
    activate = json.loads(raw_activate)
    assert activate["kind"] == "activate"
    assert activate["nonce"] == NONCE
    challenge = activate["challenge"]
    assert isinstance(challenge, str)
    return command, challenge


async def _cancel_peer(peer: asyncio.Task[None]) -> None:
    if not peer.done():
        peer.cancel()
    try:
        await peer
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def _connected_channel(
    *,
    nonce: str = NONCE,
    cutoff_delta_ns: int = 10_000_000_000,
    usage_exit: Callable[[], int | None] | None = None,
    shell: PiShellCall | None = None,
    files: PiFileCalls | None = None,
    mcp_witness: PiMcpWitnessCall | None = None,
) -> AsyncGenerator[_Pair]:
    left, right = socket.socketpair()
    left.setblocking(False)
    right.setblocking(False)
    loop = asyncio.get_running_loop()
    reader = StdioReader(MAX_FRAME_BYTES)
    reader_protocol = asyncio.StreamReaderProtocol(reader)
    writer_transport, writer_protocol = await loop.connect_accepted_socket(
        lambda: reader_protocol, left
    )
    writer = asyncio.StreamWriter(writer_transport, writer_protocol, reader, loop)
    peer_reader, peer_writer = await asyncio.open_connection(sock=right)
    clock = _MutableClock()
    revoked: list[bool] = []

    async def noop_async() -> None:
        return None

    async def noop_final(_future: asyncio.Future[None]) -> None:
        return None

    try:
        channel = BridgeChannel(
            (reader, writer),
            nonce,
            clock.monotonic_ns() + cutoff_delta_ns,
            clock,
            lambda _final: None,
            noop_async,
            noop_final,
            shell=shell,
            files=files,
            mcp_witness=mcp_witness,
            on_revoked=lambda: revoked.append(True),
            usage_exit=usage_exit,
        )
        yield _Pair(channel, peer_reader, peer_writer, clock, revoked)
    finally:
        writer.transport.abort()
        peer_writer.close()
        try:
            await peer_writer.wait_closed()
        except OSError:
            pass


def test_file_history_enforces_exact_byte_budget() -> None:
    prompt = "x" * 10
    history = FileHistory(prompt)
    base_size = len(_encode({"prompt": prompt}))
    remaining = MAX_HISTORY_BYTES - 1 - base_size
    overhead = len(_encode({"k": ""}))
    exact_payload = "a" * (remaining - overhead)

    history.retain({"k": exact_payload})
    with pytest.raises(BridgeRefused) as refused:
        history.retain({"k": ""})

    assert refused.value.code == "protocol"


@pytest.mark.asyncio
async def test_bridge_channel_rejects_bad_nonce() -> None:
    with pytest.raises(BridgeRefused) as bad_nonce:
        async with _connected_channel(nonce="not-a-hex-nonce"):
            pass

    assert bad_nonce.value.code == "protocol"


@pytest.mark.asyncio
async def test_bridge_channel_rejects_multiple_profiles(
    tmp_path_factory: pytest.TempPathFactory, kora_capture: Capture
) -> None:
    root = tmp_path_factory.mktemp("pi-profiles")
    context = context_for(kora_capture)

    async def noop_shell(
        command: str, challenge: str, cutoff_ns: int, current: Callable[[], bool]
    ) -> str:
        return ""

    async def noop_mcp(
        cutoff_ns: int, current: Callable[[], bool], bind_stop: FileStopBinding
    ) -> str:
        return ""

    class _DummyPolicyClient:
        async def decide(
            self,
            request: ToolCallRequest,
            layers: PolicyLayers,
            protected_paths: tuple[str, ...],
        ) -> PolicyDecision:
            return PolicyDecision(False, "denied")

    shell = PiShellCall(
        AllowDenyPolicy(), context, layers(), (), workspace(root), "n", noop_shell
    )
    scope = CallScope("pi", workspace(root), "n", layers(), (), False)
    mcp = PiMcpWitnessCall(
        scope, lambda _req: _DummyPolicyClient(), noop_mcp, context.clock
    )

    with pytest.raises(BridgeRefused) as refused:
        async with _connected_channel(shell=shell, mcp_witness=mcp):
            pass

    assert refused.value.code == "protocol"


@pytest.mark.asyncio
async def test_initialize_credential_prompt_and_usage_settlement(
    kora_capture: Capture,
) -> None:
    exit_code: int | None = 0

    async with _connected_channel(usage_exit=lambda: exit_code) as pair:

        async def fake_peer() -> None:
            init_cmd, init_ch = await _read_peer_command(pair.peer_reader)
            assert init_cmd["kind"] == "init"
            pair.peer_writer.write(
                _encode({"kind": "ready", "nonce": NONCE, "challenge": init_ch})
            )
            await pair.peer_writer.drain()

            cred_cmd, cred_ch = await _read_peer_command(pair.peer_reader)
            assert cred_cmd["kind"] == "credential"
            assert cred_cmd["key"] == "sk-fixture-key"
            pair.peer_writer.write(
                _encode(
                    {"kind": "credential_ready", "nonce": NONCE, "challenge": cred_ch}
                )
            )
            await pair.peer_writer.drain()

            prompt_cmd, prompt_ch = await _read_peer_command(pair.peer_reader)
            assert prompt_cmd["kind"] == "prompt"
            assert prompt_cmd["text"] == "hello"
            for frame in (
                {
                    "kind": "usage",
                    "nonce": NONCE,
                    "challenge": prompt_ch,
                    "response": 1,
                    "model": MODEL,
                    "stage": "start",
                    "gap": False,
                    "observed_at": TIME_1,
                    "input_tokens": 12,
                },
                {
                    "kind": "usage",
                    "nonce": NONCE,
                    "challenge": prompt_ch,
                    "response": 1,
                    "model": MODEL,
                    "stage": "delta",
                    "gap": False,
                    "observed_at": TIME_1,
                    "output_tokens": 4,
                },
                {
                    "kind": "usage",
                    "nonce": NONCE,
                    "challenge": prompt_ch,
                    "response": 1,
                    "model": MODEL,
                    "stage": "end",
                    "gap": False,
                    "observed_at": TIME_1,
                },
                {
                    "kind": "terminal",
                    "nonce": NONCE,
                    "challenge": prompt_ch,
                    "text": "final-answer",
                },
            ):
                pair.peer_writer.write(_encode(frame))
            pair.peer_writer.write_eof()
            await pair.peer_writer.drain()

        peer = asyncio.create_task(fake_peer())
        try:
            await pair.channel.initialize(ORIGIN, MODEL)
            secret: SecretValue = kora_capture.scope.admit("sk-fixture-key")
            await pair.channel.credential(secret)
            answer = await pair.channel.prompt("hello")
            await peer
        finally:
            await _cancel_peer(peer)
        rows, coverage = pair.channel.usage_snapshot()

    assert answer == "final-answer"
    assert len(rows) == 1
    assert rows[0].basis == "price_table"
    assert rows[0].billing_class == "api_key"
    assert rows[0].input_tokens == 12
    assert rows[0].output_tokens == 4
    assert coverage.completeness == "complete"
    assert not coverage.observation_gap


@pytest.mark.asyncio
async def test_phase_mismatch_and_prompt_validation_refuse() -> None:
    async with _connected_channel() as pair:
        with pytest.raises(BridgeRefused) as before_init:
            pair.channel.usage_snapshot()
        with pytest.raises(BridgeRefused) as skip_init:
            await pair.channel.prompt("hello")
        with pytest.raises(BridgeRefused) as oversized_prompt:
            await pair.channel.prompt("a" * (MAX_PROMPT_BYTES + 1))
        with pytest.raises(BridgeRefused) as oversized_append:
            await pair.channel.prompt(
                "ok", system_prompt_append="a" * (MAX_FRAME_BYTES + 1)
            )

    assert before_init.value.code == "protocol"
    assert skip_init.value.code == "protocol"
    assert oversized_prompt.value.code == "protocol"
    assert oversized_append.value.code == "protocol"
    assert pair.revoked == []


@pytest.mark.asyncio
async def test_reported_failure_revokes_channel() -> None:
    async with _connected_channel() as pair:

        async def fail_peer() -> None:
            _, init_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode(
                    {
                        "kind": "failure",
                        "nonce": NONCE,
                        "challenge": init_ch,
                        "code": "startup",
                    }
                )
            )
            await pair.peer_writer.drain()

        peer = asyncio.create_task(fail_peer())
        try:
            with pytest.raises(BridgeReportedFailure) as failure:
                await pair.channel.initialize(ORIGIN, MODEL)
            await peer
        finally:
            await _cancel_peer(peer)

    assert failure.value.code == "startup"
    assert failure.value.status is None
    assert pair.revoked == [True]


@pytest.mark.asyncio
async def test_trailing_bytes_after_terminal_refuses_protocol(
    kora_capture: Capture,
) -> None:
    async with _connected_channel(usage_exit=lambda: 0) as pair:

        async def trailing_peer() -> None:
            _, init_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode({"kind": "ready", "nonce": NONCE, "challenge": init_ch})
            )
            await pair.peer_writer.drain()
            _, cred_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode(
                    {"kind": "credential_ready", "nonce": NONCE, "challenge": cred_ch}
                )
            )
            await pair.peer_writer.drain()
            _, prompt_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode(
                    {
                        "kind": "terminal",
                        "nonce": NONCE,
                        "challenge": prompt_ch,
                        "text": "final-answer",
                    }
                )
                + b"x"
            )
            pair.peer_writer.write_eof()
            await pair.peer_writer.drain()

        peer = asyncio.create_task(trailing_peer())
        try:
            await pair.channel.initialize(ORIGIN, MODEL)
            await pair.channel.credential(kora_capture.scope.admit("sk-fixture-key"))
            with pytest.raises(BridgeRefused) as refused:
                await pair.channel.prompt("hello")
            await peer
        finally:
            await _cancel_peer(peer)

    assert refused.value.code == "protocol"
    assert pair.revoked == [True]


@pytest.mark.asyncio
async def test_deadline_and_revoke_are_idempotent_and_note_usage_gap() -> None:
    async with _connected_channel(cutoff_delta_ns=0) as expired_pair:
        with pytest.raises(BridgeRefused) as deadline:
            await expired_pair.channel.initialize(ORIGIN, MODEL)
        expired_pair.channel.revoke()

    async with _connected_channel(usage_exit=lambda: 1) as gap_pair:

        async def init_peer() -> None:
            _, init_ch = await _read_peer_command(gap_pair.peer_reader)
            gap_pair.peer_writer.write(
                _encode({"kind": "ready", "nonce": NONCE, "challenge": init_ch})
            )
            await gap_pair.peer_writer.drain()

        peer = asyncio.create_task(init_peer())
        try:
            await gap_pair.channel.initialize(ORIGIN, MODEL)
            await peer
        finally:
            await _cancel_peer(peer)
        gap_pair.channel.revoke()
        gap_pair.channel.revoke()
        _, coverage = gap_pair.channel.usage_snapshot()

    assert deadline.value.code == "deadline"
    assert expired_pair.revoked == [True]
    assert gap_pair.revoked == [True]
    assert coverage.observation_gap


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["non-canonical", "oversized"])
async def test_rejects_oversized_or_non_canonical_usage_frame(
    kora_capture: Capture, violation: str
) -> None:
    async with _connected_channel(usage_exit=lambda: 0) as pair:

        async def peer_script() -> None:
            _, init_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode({"kind": "ready", "nonce": NONCE, "challenge": init_ch})
            )
            await pair.peer_writer.drain()
            _, cred_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode(
                    {"kind": "credential_ready", "nonce": NONCE, "challenge": cred_ch}
                )
            )
            await pair.peer_writer.drain()
            _, prompt_ch = await _read_peer_command(pair.peer_reader)
            frame: dict[str, object] = {
                "kind": "usage",
                "nonce": NONCE,
                "challenge": prompt_ch,
                "response": 1,
                "model": MODEL,
                "stage": "start",
                "gap": False,
                "observed_at": TIME_1,
            }
            if violation == "oversized":
                base = _encode(frame)
                pad_len = MAX_USAGE_BYTES + 1 - len(_encode({**frame, "pad": ""}))
                frame["pad"] = "a" * pad_len
                payload = _encode(frame)
                assert len(base) <= MAX_USAGE_BYTES < len(payload)
            else:
                payload = json.dumps(frame, separators=(", ", ": ")).encode() + b"\n"
                assert len(payload) <= MAX_USAGE_BYTES
            pair.peer_writer.write(payload)
            await pair.peer_writer.drain()

        peer = asyncio.create_task(peer_script())
        try:
            await pair.channel.initialize(ORIGIN, MODEL)
            await pair.channel.credential(kora_capture.scope.admit("sk-fixture-key"))
            with pytest.raises(BridgeRefused) as refused:
                await pair.channel.prompt("hello")
            await peer
        finally:
            await _cancel_peer(peer)

    assert refused.value.code == "protocol"
    assert pair.revoked == [True]


@pytest.mark.asyncio
async def test_cancellation_during_prompt_revokes_channel(
    kora_capture: Capture,
) -> None:
    prompt_seen = asyncio.Event()

    async with _connected_channel(usage_exit=lambda: 0) as pair:

        async def silent_peer() -> None:
            _, init_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode({"kind": "ready", "nonce": NONCE, "challenge": init_ch})
            )
            await pair.peer_writer.drain()
            _, cred_ch = await _read_peer_command(pair.peer_reader)
            pair.peer_writer.write(
                _encode(
                    {"kind": "credential_ready", "nonce": NONCE, "challenge": cred_ch}
                )
            )
            await pair.peer_writer.drain()
            await _read_peer_command(pair.peer_reader)
            prompt_seen.set()
            await asyncio.Event().wait()

        peer = asyncio.create_task(silent_peer())
        try:
            await pair.channel.initialize(ORIGIN, MODEL)
            await pair.channel.credential(kora_capture.scope.admit("sk-fixture-key"))
            task = asyncio.create_task(pair.channel.prompt("hello"))
            await asyncio.wait_for(prompt_seen.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            await _cancel_peer(peer)

    assert pair.revoked == [True]
