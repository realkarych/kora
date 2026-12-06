import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import stat
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

import pytest

from kora.conformance.capture import Capture, captured
from kora.conformance.common import (
    CONFORMANCE_COMPONENT,
    INSTANCE_ID,
    context_for,
    utc_now,
)
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import decode_strict_json
from kora.observability import Level, LoggingSettings
from kora.plugins.harness.pi.bridge_protocol import (
    MAX_FRAME_BYTES,
    BridgeChannel,
    BridgeRefused,
)
from kora.plugins.harness.pi.file_call import PiFileCalls
from kora.plugins.harness.pi.installation import (
    InstallationRefused,
    PiInstallation,
    verify_mcp_witness_installation,
    verify_pi_installation,
)
from kora.plugins.harness.pi.mcp_witness_call import (
    PiMcpWitnessCall,
)
from kora.plugins.harness.pi.shell_call import (
    PiShellCall,
    ShellCallRefused,
)
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.plugins.runtime.local.bound_checkout import (
    BoundCheckout,
)
from kora.plugins.runtime.local.pi_session import PiSession, PiSessionGrant
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.scoped_shell import (
    BASH_PATH,
    ScopedShell,
    ScopedShellAdmission,
    ScopedShellError,
)
from kora.protocols.common import (
    ProtocolContext,
)
from kora.protocols.lifetime import (
    OperationId,
    ProcessLaunch,
    ProcessRegistration,
    new_operation_id,
)
from kora.protocols.policy import (
    PolicyDecision,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.secret_value import SecretScope
from kora.protocols.time import Clock, SystemClock
from kora.runner.channels import (
    ChannelError,
    ChannelFailure,
    wait_future,
)
from kora.runner.child_wait import (
    Readiness,
)
from kora.runner.identity import NativeIdentityReader
from kora.runner.installed_executable import ExecutablePin, verify_installed_executable
from kora.runner.process_stdio import GatedStdio, StdioReader, StdioStreams
from kora.runner.processes import GatedProcess
from tests.plugins.harness.claude.scripted_model import end_stream, sse, tool_stream
from tests.plugins.policy.policy_support import layers, workspace
from tests.plugins.runtime.local.test_scoped_shell import (
    subreaper,
)

SECOND: Final[int] = 1_000_000_000


PROCESS_CLEANUP_NS: Final[int] = 6 * SECOND


MODEL: Final[str] = "claude-sonnet-4-5-20250929"


FIXTURE_KEY: Final[str] = "pi-sdk-scripted-credential-9f71"


PROMPT: Final[str] = "Produce the fixed witness value."


AMBIENT: Final[str] = "PI_DISCOVERY_CANARY_4ccbd"


MODEL_BYTES: Final[int] = 256 * 1024


NONCE: Final[str] = "a09178ca09f84c2795d3c48a0679b741"


@dataclass(frozen=True)
class Request:
    line: str
    authorized: bool
    document: JsonObject


class ModelPeer:
    def __init__(
        self,
        *,
        hold: bool = False,
        redirect: str | None = None,
        padding_records: int = 0,
        response_gate: asyncio.Event | None = None,
        reported_model: str = MODEL,
        reported_stop: str = "end_turn",
        responses: tuple[bytes, ...] = (),
        response_prefix: bytes = b"",
        key: str = FIXTURE_KEY,
        interrupted: bool = False,
    ) -> None:
        self.interrupted = interrupted
        self.hold: bool = hold
        self.redirect: str | None = redirect
        self.padding_records: int = padding_records
        self.response_gate: asyncio.Event | None = response_gate
        self.reported_model: str = reported_model
        self.reported_stop: str = reported_stop
        self.responses = responses
        self.response_prefix = response_prefix
        self.key = key
        self.connections = 0
        self.header_count = 0
        self.received: asyncio.Event = asyncio.Event()
        self.responding: asyncio.Event = asyncio.Event()
        self.continuing: asyncio.Event = asyncio.Event()
        self.continuation_gate: asyncio.Event | None = None
        self.observe_request: Callable[[int], None] | None = None
        self.requests: list[Request] = []
        self.tasks: set[asyncio.Task[None]] = set()
        self.origin: str = ""

    def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        if (
            len(self.tasks) >= max(2, len(self.responses))
            or sum(not task.done() for task in self.tasks) >= 2
        ):
            writer.close()
            return
        self.tasks.add(asyncio.create_task(self.serve(reader, writer)))

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            async with asyncio.timeout(10):
                headers = (
                    (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
                )
                fields = dict(
                    (key.lower(), value.strip())
                    for line in headers[1:-2]
                    for key, value in (line.split(":", 1),)
                )
                self.header_count += 1
                length = int(fields.get("content-length", "0"))
                if not 0 < length <= MODEL_BYTES:
                    return
                document = decode_strict_json(
                    await reader.readexactly(length), MODEL_BYTES, 16
                )
                if not isinstance(document, dict):
                    return
                response_index = len(self.requests)
                self.requests.append(
                    Request(headers[0], fields.get("x-api-key") == self.key, document)
                )
                if self.observe_request is not None:
                    self.observe_request(response_index)
                self.received.set()
                if response_index == 1:
                    self.continuing.set()
                    if self.continuation_gate is not None:
                        await self.continuation_gate.wait()
                if self.response_gate is not None:
                    await self.response_gate.wait()
                if self.redirect is not None:
                    headers_out = (
                        "HTTP/1.1 307 Temporary Redirect\r\n"
                        f"Location: {self.redirect}/v1/messages?beta=true\r\n"
                        "Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    writer.write(headers_out.encode())
                elif self.hold:
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                        + self.response_prefix
                    )
                    await writer.drain()
                    self.responding.set()
                    await reader.read(1)
                else:
                    comment = b": " + b"x" * 2996 + b"\n\n"
                    body = comment * self.padding_records + end_stream(
                        self.reported_model
                    ).replace(b'"end_turn"', f'"{self.reported_stop}"'.encode())
                    if self.responses:
                        if response_index >= len(self.responses):
                            return
                        body = self.responses[response_index]
                    headers_out = (
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                        f"Content-Length: {len(body) + int(self.interrupted)}\r\n"
                        "Connection: close\r\n\r\n"
                    )
                    writer.write(headers_out.encode() + body)
                await writer.drain()
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            return
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionResetError:
                if (
                    not self.hold
                    and self.response_gate is None
                    and not self.padding_records
                    and not self.responses
                ):
                    raise


@asynccontextmanager
async def model_peer(
    *,
    hold: bool = False,
    redirect: str | None = None,
    padding_records: int = 0,
    response_gate: asyncio.Event | None = None,
    reported_model: str = MODEL,
    reported_stop: str = "end_turn",
    responses: tuple[bytes, ...] = (),
    response_prefix: bytes = b"",
    key: str = FIXTURE_KEY,
    interrupted: bool = False,
) -> AsyncGenerator[ModelPeer]:
    peer = ModelPeer(
        hold=hold,
        redirect=redirect,
        padding_records=padding_records,
        response_gate=response_gate,
        reported_model=reported_model,
        reported_stop=reported_stop,
        responses=responses,
        response_prefix=response_prefix,
        key=key,
        interrupted=interrupted,
    )
    server = await asyncio.start_server(peer.accept, "127.0.0.1", 0, limit=16_384)
    assert server.sockets
    _, port = cast(tuple[str, int], server.sockets[0].getsockname())
    peer.origin = f"http://127.0.0.1:{port}"
    try:
        async with server:
            yield peer
    finally:
        async with asyncio.timeout(5):
            await asyncio.gather(*peer.tasks)


@pytest.fixture(scope="module")
def stage_path() -> Path:
    return Path(os.environ["KORA_PI_SDK_STAGE"])


@pytest.fixture
def kora_capture() -> Generator[Capture]:
    with captured(
        CONFORMANCE_COMPONENT, LoggingSettings(level=Level.DEBUG), INSTANCE_ID, utc_now
    ) as capture:
        yield capture


@pytest.fixture(scope="module")
def installation(stage_path: Path) -> PiInstallation:
    clock = SystemClock()
    return verify_pi_installation(stage_path, clock.monotonic_ns() + 15 * SECOND, clock)


@pytest.fixture(scope="module")
def mcp_witness_installation(stage_path: Path) -> PiInstallation:
    digest = os.environ["KORA_PI_MCP_WITNESS_MANIFEST_SHA256"]
    if stage_path.name != "ordinary" or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise InstallationRefused()
    clock = SystemClock()
    return verify_mcp_witness_installation(
        stage_path.parent / "mcp-witness",
        digest,
        clock.monotonic_ns() + 15 * SECOND,
        clock,
    )


def seed_discovery(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "settings.json").write_text('{"defaultModel":"' + AMBIENT + '"}')
    (root / "AGENTS.md").write_text(AMBIENT)
    extensions = root / "extensions"
    extensions.mkdir()
    (extensions / "canary.ts").write_text(
        "import { writeFileSync } from 'node:fs';\n"
        "export default function check() {\n"
        "  writeFileSync('pi-extension-loaded', '1');\n"
        "}\n"
    )
    (root / "commands").mkdir()


def fixture_paths(root: Path) -> dict[Path, int]:
    return {path: stat.S_IFMT(path.lstat().st_mode) for path in root.rglob("*")}


class FixtureFiles:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.paths = fixture_paths(root)
        self.files = {
            path: path.read_bytes()
            for path, kind in self.paths.items()
            if kind == stat.S_IFREG
        }

    def assert_unchanged(self) -> None:
        assert fixture_paths(self.root) == self.paths
        for path, content in self.files.items():
            assert path.stat().st_size == len(content)
            assert path.read_bytes() == content


class PiGate(PiSession):
    def __init__(
        self,
        installation: PiInstallation,
        grant: PiSessionGrant,
        reaper: AdoptedReaper,
        scan_clock: Clock | None,
        capture: Capture | None,
    ) -> None:
        self._barrier: tuple[asyncio.Event, asyncio.Event] | None = None
        self._scan_clock = scan_clock
        self.shell: PiShellCall | None = None
        self.files: PiFileCalls | None = None
        self.mcp_call: PiMcpWitnessCall | None = None
        self.channel_type: type[BridgeChannel] = BridgeChannel
        super().__init__(
            installation,
            grant,
            reaper,
            cleanup_ns=PROCESS_CLEANUP_NS,
            term_ns=2 * SECOND,
            log=capture.diagnostics.logger("runtime.local.runner") if capture else None,
        )

    def _require_ordinary_installation(self, installation: PiInstallation) -> None:
        if installation.witness_digest is None:
            super()._require_ordinary_installation(installation)

    @property
    def checkout(self) -> BoundCheckout:
        return self._checkout

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def cutoff_ns(self) -> int:
        return self._cutoff_ns

    @property
    def nonce(self) -> str:
        return self._nonce

    @property
    def identities(self) -> NativeIdentityReader:
        return self._identities

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def owner(self) -> GatedProcess:
        return self._process()

    @property
    def pid(self) -> int:
        registration = self.owner.registration
        assert registration is not None
        return registration.process.pid

    @property
    def recipe(self) -> ProcessLaunch:
        return self._launch_recipe()

    @property
    def streams(self) -> StdioStreams:
        assert self._streams is not None
        return self._streams

    @property
    def channel(self) -> BridgeChannel | None:
        return self._channel

    def _scan_installation(self) -> None:
        if self._scan_clock is None:
            super()._scan_installation()
        else:
            self._installation.recheck(self._cutoff_ns, self._scan_clock)

    async def _before_activation(self) -> None:
        if self._barrier is not None:
            appeared, approval = self._barrier
            appeared.set()
            await approval.wait()
        await super()._before_activation()

    async def start(
        self,
        origin: str,
        model: str = MODEL,
        barrier: tuple[asyncio.Event, asyncio.Event] | None = None,
    ) -> None:
        if barrier is None:
            await super().start(origin, model)
        else:
            channel = await self.connect(barrier)
            await channel.initialize(origin, model)

    async def connect(
        self, barrier: tuple[asyncio.Event, asyncio.Event] | None = None
    ) -> BridgeChannel:
        self._barrier = barrier
        try:
            return await self._connect()
        finally:
            self._barrier = None

    def _new_channel(self, streams: StdioStreams) -> BridgeChannel:
        if self.shell is None and self.files is None and self.mcp_call is None:
            return super()._new_channel(streams)
        return self.channel_type(
            streams,
            self.nonce,
            self.cutoff_ns,
            self.clock,
            self.require_binding,
            self.recheck_installation,
            self.require_final_binding,
            self.shell,
            self.stop,
            usage_exit=self._usage_exit,
            files=self.files,
            mcp_witness=self.mcp_call,
        )

    async def key(self, capture: Capture, key: str = FIXTURE_KEY) -> None:
        await self.credential(lambda: capture.scope.admit(key))

    async def assert_grant_reuse_refused(self, origin: str) -> None:
        duplicate = PiSession(
            self._installation,
            self._grant,
            self._reaper,
            cleanup_ns=PROCESS_CLEANUP_NS,
            term_ns=2 * SECOND,
        )
        try:
            with pytest.raises(BridgeRefused) as refused:
                await duplicate.start(origin, MODEL)
            assert refused.value.code == "protocol"
        finally:
            assert await duplicate.release(natural=False) is None

    def assert_standard_installation_refused(
        self, installation: PiInstallation
    ) -> None:
        with pytest.raises(InstallationRefused):
            PiSession(
                installation,
                self._grant,
                self._reaper,
                cleanup_ns=PROCESS_CLEANUP_NS,
                term_ns=2 * SECOND,
            )

    def assert_reaped(self) -> None:
        assert self.closed
        assert self.owner.closed
        if self._streams is not None:
            reader, writer = self._streams
            assert isinstance(reader, StdioReader)
            assert reader.input_closed
            assert writer.get_extra_info("socket").fileno() == -1
        with pytest.raises(ChildProcessError):
            os.waitpid(self.pid, os.WNOHANG)

    async def wait_for_terminal_exit(self) -> None:
        probe = self._child_probe
        if probe is None:
            await self.owner.wait_exit(self.cutoff_ns)
            return

        watch_child = self._watch_child
        assert watch_child is not None
        self.require_binding()
        registration = self.owner.registration
        assert registration is not None
        assert probe.read(registration) is Readiness.NOT_READY
        await self.owner.wait_exit(self.cutoff_ns)
        while self.clock.monotonic_ns() < self.cutoff_ns:
            watch = watch_child(registration.process.pid)
            try:
                assert self.owner.registration == registration
                readiness = probe.read(registration)
                assert readiness is not Readiness.MISMATCH
                if readiness is Readiness.READY:
                    break
                await wait_future(watch.changed, self.cutoff_ns, self.clock)
            finally:
                watch.close()
        else:
            raise ChannelError(ChannelFailure.DEADLINE)
        self.require_binding(allow_exit=True)


@asynccontextmanager
async def witness(
    installation: PiInstallation,
    directory: Path,
    *,
    capture: Capture | None = None,
    scan_clock: Clock | None = None,
    clock: Clock | None = None,
    reaper: AdoptedReaper | None = None,
) -> AsyncGenerator[PiGate]:
    root = directory.resolve()
    checkout_path = root / "checkout"
    seed_discovery(checkout_path)
    seed_discovery(checkout_path / ".pi")
    home = root / "role"
    home.mkdir(mode=0o700)
    ambient_agent = home / ".pi" / "agent"
    seed_discovery(ambient_agent)
    (ambient_agent / "auth.json").write_text(
        '{"anthropic":{"type":"api_key","key":"' + AMBIENT + '"}}'
    )
    checkout = BoundCheckout.capture(checkout_path)
    placement = BoundCheckout.capture(home)
    effective_clock = SystemClock() if clock is None else clock
    scope = SecretScope(None) if capture is None else capture.scope
    grant = PiSessionGrant(
        checkout,
        placement,
        new_operation_id(),
        scope,
        effective_clock,
        effective_clock.monotonic_ns() + 10 * SECOND,
    )
    wait_owner = AdoptedReaper() if reaper is None else reaper
    owner = PiGate(installation, grant, wait_owner, scan_clock, capture)
    try:
        yield owner
    finally:
        try:
            if not owner.closed:
                await owner.release(natural=False)
        finally:
            if owner.closed:
                try:
                    placement.close()
                finally:
                    checkout.close()
                shutil.rmtree(home)


class ReceiptWaitClock(SystemClock):
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self._expired = asyncio.Event()
        self._observed_deadline: int | None = None
        self._offset_ns = 0
        self._expire_after_sample = False

    def observe(self, cutoff_ns: int) -> None:
        self._observed_deadline = cutoff_ns

    def expire(self) -> None:
        assert self._observed_deadline is not None
        self._offset_ns = max(0, self._observed_deadline - super().monotonic_ns())
        self._expired.set()

    def expire_after_next_sample(self) -> None:
        self._expire_after_sample = True

    def monotonic_ns(self) -> int:
        current_ns = super().monotonic_ns() + self._offset_ns
        if self._expire_after_sample:
            self._expire_after_sample = False
            self.expire()
        return current_ns

    async def sleep_until(self, deadline_ns: int) -> None:
        if deadline_ns != self._observed_deadline:
            await super().sleep_until(deadline_ns)
            return
        self.entered.set()
        try:
            async with asyncio.timeout((deadline_ns - self.monotonic_ns()) / SECOND):
                await self._expired.wait()
        except TimeoutError:
            return


@asynccontextmanager
async def prepared_channel(
    capture: Capture,
    clock: Clock,
    require_binding: Callable[[bool], None] | None = None,
    recheck_installation: Callable[[], Awaitable[None]] | None = None,
    require_final_binding: Callable[[asyncio.Future[None]], Awaitable[None]]
    | None = None,
    shell: PiShellCall | None = None,
) -> AsyncGenerator[tuple[BridgeChannel, asyncio.StreamReader, StdioStreams, str]]:
    socket_end, held = socket.socketpair()
    with socket_end, held:
        socket_end.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
        stdio = GatedStdio(socket_end, MAX_FRAME_BYTES - 1)
        socket_clock = SystemClock()
        await stdio.prepare(socket_clock.monotonic_ns() + 5 * SECOND, socket_clock)
        streams = stdio.borrow()
        peer_stdio = GatedStdio(held, MAX_FRAME_BYTES - 1)
        await peer_stdio.prepare(socket_clock.monotonic_ns() + 5 * SECOND, socket_clock)
        peer = peer_stdio.borrow()

        def socket_live(_allow_exit: bool = False) -> None:
            if socket_end.fileno() < 0:
                raise BridgeRefused("closed")

        async def socket_recheck() -> None:
            socket_live()

        async def socket_final_binding(_revoked: asyncio.Future[None]) -> None:
            (require_binding or socket_live)(True)

        channel = BridgeChannel(
            streams,
            NONCE,
            clock.monotonic_ns() + 5 * SECOND,
            clock,
            require_binding or socket_live,
            recheck_installation or socket_recheck,
            require_final_binding or socket_final_binding,
            shell,
        )
        reader, _ = streams
        peer_reader, peer_writer = peer
        try:
            async with asyncio.timeout(5):
                init = asyncio.create_task(
                    channel.initialize("http://127.0.0.1:1", MODEL)
                )
                init_challenge = await control_challenge(peer_reader, "init")
                peer_writer.write(bridge_reply("ready", init_challenge))
                await peer_writer.drain()
                await init
                key = asyncio.create_task(
                    channel.credential(capture.scope.admit(FIXTURE_KEY))
                )
                key_challenge = await control_challenge(peer_reader, "credential")
                assert key_challenge != init_challenge
                peer_writer.write(bridge_reply("credential_ready", key_challenge))
                await peer_writer.drain()
                await key
            yield channel, reader, peer, key_challenge
        finally:
            channel.revoke()
            cutoff = socket_clock.monotonic_ns() + 5 * SECOND
            await asyncio.gather(
                stdio.settle(cutoff, socket_clock),
                peer_stdio.settle(cutoff, socket_clock),
            )


async def control_challenge(reader: asyncio.StreamReader, kind: str) -> str:
    frame = decode_strict_json(await reader.readline(), MAX_FRAME_BYTES, 1)
    assert isinstance(frame, dict)
    assert frame.get("kind") == kind
    assert frame.get("nonce") == NONCE
    assert "challenge" not in frame
    activation = decode_strict_json(await reader.readline(), MAX_FRAME_BYTES, 1)
    assert isinstance(activation, dict)
    challenge = activation.get("challenge")
    assert isinstance(challenge, str)
    assert len(challenge) == 32
    assert activation == {"kind": "activate", "nonce": NONCE, "challenge": challenge}
    return challenge


def bridge_reply(kind: str, challenge: str) -> bytes:
    text = ',"text":"done"' if kind == "terminal" else ""
    return (
        f'{{"kind":"{kind}","nonce":"{NONCE}","challenge":"{challenge}"{text}}}\n'
    ).encode()


class ObservedBashPolicy(AllowDenyPolicy):
    def __init__(self, release: asyncio.Event | None = None) -> None:
        super().__init__()
        self.requests: list[ToolCallRequest] = []
        self.decisions: list[PolicyDecision] = []
        self.entered: asyncio.Event = asyncio.Event()
        self.cancelled: asyncio.Event = asyncio.Event()
        self.release = release

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        self.requests.append(request)
        self.entered.set()
        try:
            if self.release is not None:
                await self.release.wait()
            decision = await super().decide(request, layers, protected_paths, ctx)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        self.decisions.append(decision)
        return decision


class BashQualification:
    def __init__(
        self,
        gate: PiGate,
        scoped: ScopedShell,
        checked_policy: ObservedBashPolicy,
    ) -> None:
        self.gate = gate
        self.scoped = scoped
        self.policy = checked_policy
        self.results: list[str] = []
        self.dispatches: int = 0
        self.on_admission_check: Callable[[], None] | None = None

    async def require_shell_settled(self, capture: Capture) -> None:
        settled = await self.scoped.settle(
            self.gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
        )
        assert settled, json.dumps(
            [
                record
                for record in capture.reader.records()
                if record.get("event")
                in ("runtime.local.command_stop", "runtime.local.scoped_shell")
            ],
            sort_keys=True,
        )

    async def dispatch(
        self,
        command: str,
        operation: OperationId,
        cutoff: int,
        current: Callable[[], bool],
    ) -> str:
        self.dispatches += 1

        def still_admitted() -> bool:
            if self.on_admission_check is not None:
                self.on_admission_check()
            return current()

        try:
            result = await self.scoped.run(
                ScopedShellAdmission(command, operation, cutoff, still_admitted)
            )
        except ScopedShellError:
            raise ShellCallRefused() from None
        encoded = json.dumps(
            {"exit_code": result.exit_code, "stdout": result.stdout},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self.results.append(encoded)
        return encoded


@asynccontextmanager
async def bash_witness(
    installation: PiInstallation,
    directory: Path,
    capture: Capture,
    chosen_layers: PolicyLayers | None = None,
    *,
    protected: tuple[str, ...] = (),
    policy_release: asyncio.Event | None = None,
) -> AsyncGenerator[BashQualification]:
    reaper = AdoptedReaper(grace_ns=0, interval=0.02)
    with subreaper():
        reaper.start()
        try:
            async with witness(
                installation, directory, capture=capture, reaper=reaper
            ) as gate:
                content = BASH_PATH.read_bytes()
                pin = ExecutablePin(len(content), hashlib.sha256(content).hexdigest())
                executable = verify_installed_executable(
                    BASH_PATH, pin, gate.cutoff_ns, gate.clock
                )
                shell_home = directory / "shell-home"
                shell_tmp = directory / "shell-temp"
                shell_home.mkdir()
                shell_tmp.mkdir()

                def sdk_sibling() -> tuple[ProcessRegistration, ...]:
                    registration = gate.owner.registration
                    return () if registration is None else (registration,)

                scoped = ScopedShell(
                    gate.checkout,
                    executable,
                    pin,
                    home=shell_home,
                    temporary=shell_tmp,
                    attempt_token=capture.scope.admit(
                        "pi-qualification-attempt-marker"
                    ),
                    secrets=capture.scope,
                    clock=gate.clock,
                    reaper=reaper,
                    siblings=sdk_sibling,
                )
                checked_policy = ObservedBashPolicy(policy_release)
                qualification = BashQualification(gate, scoped, checked_policy)
                gate.shell = PiShellCall(
                    checked_policy,
                    context_for(capture),
                    chosen_layers or layers(),
                    protected,
                    workspace(gate.checkout.path),
                    "graph.node",
                    qualification.dispatch,
                )
                try:
                    yield qualification
                finally:
                    await qualification.require_shell_settled(capture)
        finally:
            await reaper.stop()


def requested_bash(command: str) -> bytes:
    return tool_stream(MODEL, "bash", {"command": command})


def usage_stream(stream: bytes, start: bytes, delta: bytes) -> bytes:
    first, *blocks, last, stop, ending = stream.split(b"\n\n")
    return b"\n\n".join(
        (
            first.split(b',"usage":')[0] + b',"usage":' + start + b"}}",
            *blocks,
            last.split(b',"usage":')[0] + b',"usage":' + delta + b"}",
            stop,
            ending,
        )
    )


def usage_wire(challenge: str, /, **fields: JsonValue) -> bytes:
    frame: JsonObject = {
        "kind": "usage",
        "response": 1,
        "stage": "start",
        "model": MODEL,
        "gap": False,
        "observed_at": "2026-11-28T10:11:12.123Z",
        "nonce": NONCE,
        "challenge": challenge,
    }
    return json.dumps(frame | fields, separators=(",", ":")).encode() + b"\n"


def leading_block(stream: bytes, block: dict[str, object]) -> bytes:
    first, rest = stream.split(b"\n\n", 1)
    shifted = rest.replace(b'"index":0', b'"index":1')
    return (
        first
        + b"\n\n"
        + sse(
            [
                (
                    "content_block_start",
                    {"type": "content_block_start", "index": 0, "content_block": block},
                ),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ]
        )
        + shifted
    )


def terminal_text_stream(text: str) -> bytes:
    return end_stream(MODEL).replace(b'"done"', json.dumps(text).encode())


def tool_result(request: Request) -> JsonObject:
    messages = request.document["messages"]
    assert isinstance(messages, list)
    user = messages[-1]
    assert isinstance(user, dict)
    content = user["content"]
    assert isinstance(content, list)
    assert len(content) == 1
    assert isinstance(content[0], dict)
    return content[0]


async def receive_staged_pi_report(
    listener: socket.socket,
    finished: asyncio.Task[tuple[bytes, bytes]],
) -> tuple[socket.socket, bytes]:
    loop = asyncio.get_running_loop()
    accepting = asyncio.create_task(loop.sock_accept(listener))
    try:
        await asyncio.wait((accepting, finished), return_when=asyncio.FIRST_COMPLETED)
        if not accepting.done():
            stdout, stderr = finished.result()
            pytest.fail(
                f"Installed Pi parent exited before its witness: {stdout!r}\n{stderr!r}"
            )
        endpoint, _ = accepting.result()
        with endpoint:
            endpoint.setblocking(False)
            payload = bytearray()
            while not payload.endswith(b"\n"):
                chunk = await loop.sock_recv(endpoint, 4096)
                assert chunk
                payload.extend(chunk)
                assert len(payload) <= 8192
            return endpoint.dup(), bytes(payload)
    finally:
        if not accepting.done():
            accepting.cancel()
            await asyncio.gather(accepting, return_exceptions=True)
