import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import ExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, Protocol, cast

import pytest

from kora.cli.conformance import CommandResult
from kora.conformance.capture import Capture, captured
from kora.conformance.common import (
    CONFORMANCE_COMPONENT,
    INSTANCE_ID,
    context_for,
    utc_now,
)
from kora.conformance.journal import JournalSnapshot
from kora.conformance.lifetime import LifetimeError, ParentLifetime
from kora.ir.cost import MAX_TOKEN
from kora.ir.globs import Fuel
from kora.ir.json import JsonObject, JsonObjectField, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.observability import Level, LoggingSettings
from kora.plugins.harness.pi.bridge_protocol import (
    MAX_FRAME_BYTES,
    MAX_HISTORY_BYTES,
    MAX_PROMPT_BYTES,
    MAX_USAGE_BYTES,
    BridgeChannel,
    BridgeRefused,
    FileHistory,
)
from kora.plugins.harness.pi.file_call import FileOperation, PiFileCalls
from kora.plugins.harness.pi.installation import (
    InstallationRefused,
    PiInstallation,
    verify_mcp_witness_installation,
    verify_pi_installation,
)
from kora.plugins.harness.pi.mcp_witness_call import (
    MCP_WITNESS_TOOL,
    POLICY_DENIED,
    McpWitnessRefused,
    PiMcpWitnessCall,
)
from kora.plugins.harness.pi.shell_call import (
    BashRequest,
    PiShellCall,
    ShellCallRefused,
)
from kora.plugins.policy.allow_deny import AllowDenyPolicy, McpWitnessPolicy
from kora.plugins.policy.allow_deny.arguments import (
    ArgumentInvalid,
    checked_absence,
    same_link,
)
from kora.plugins.runtime.local.bound_checkout import (
    BoundCheckout,
    BoundCheckoutError,
    CheckoutFailure,
)
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FILE,
    PI_READ_FIXTURES,
    PI_READ_KEY,
    PI_READ_TEXT,
    PI_TEXT_ATTEMPTS,
    PI_TEXT_FIXTURES,
    PiReadInputs,
    PiReadIntent,
    PiReadObserved,
    pi_read_workload,
)
from kora.plugins.runtime.local.pi_session import PiSession, PiSessionGrant
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.plugins.runtime.local.scoped_shell import (
    BASH_PATH,
    OUTPUT_BYTES,
    ScopedShell,
    ScopedShellAdmission,
    ScopedShellError,
)
from kora.protocols.common import (
    FileStopBinding,
    PolicyFileEvidence,
    PolicyPathEvidence,
    ProtocolContext,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import (
    CleanupOutcome,
    CleanupReference,
    ClosureReport,
    InvocationId,
    LifetimeReason,
    LocalRuntimeRegistration,
    OperationId,
    OriginalOutcome,
    ProcessDomain,
    ProcessLaunch,
    ProcessRegistration,
    ReservationRequest,
    ResourceId,
    ResourceKind,
    ResourceState,
    TemporaryTreeRegistration,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.policy import (
    PolicyClient,
    PolicyDecision,
    PolicyFileRefused,
    PolicyFileTool,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.secret_value import SecretScope, SecretValue
from kora.protocols.time import Clock, SystemClock
from kora.runner.agent import BoundPolicy
from kora.runner.calls import CallScope
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
    wait_future,
)
from kora.runner.child_wait import (
    ChildWatch,
    KernelChildWatch,
    Readiness,
    native_direct_child_wait,
)
from kora.runner.filesystem import DirectoryAnchor, FileIdentity
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.runner.installed_executable import ExecutablePin, verify_installed_executable
from kora.runner.native_io import observed
from kora.runner.process_stdio import GatedStdio, StdioReader, StdioStreams
from kora.runner.processes import GatedProcess, start_gated
from tests.conformance.lifetime_support import (
    ControlledLifetimeClock,
    dispose_test_owner,
    installed_launcher,
    limits,
    retained_journal,
)
from tests.plugins.harness.claude.scripted_model import end_stream, sse, tool_stream
from tests.plugins.harness.codex.selected_gated_stdio import native_environment
from tests.plugins.policy.policy_support import layers, policy, workspace
from tests.plugins.runtime.local.frames_support import StepClock
from tests.plugins.runtime.local.mcp_witness_peer import (
    DESCRIPTION,
    MALFORMED,
    MODE,
    RESULT,
    STDERR,
)
from tests.plugins.runtime.local.pi_mcp_witness import (
    McpLaunchBarrier,
    McpWitnessPeer,
    parse_mcp_response,
)
from tests.plugins.runtime.local.test_scoped_file import (
    ReceiptReaper,
    VerifyBarrier,
    WitnessRead,
)
from tests.plugins.runtime.local.test_scoped_file_mutation import HOLD_REVALIDATION
from tests.plugins.runtime.local.test_scoped_shell import (
    DESCENDANT,
    assert_gone,
    current_identity,
    gate_descriptors,
    python_command,
    subreaper,
)
from tests.support.configured_conformance import (
    installed_conformance as installed_conformance,
)
from tests.support.local_peers import until
from tests.support.provider_tooling import InstalledTooling

SECOND: Final[int] = 1_000_000_000
PROCESS_CLEANUP_NS: Final[int] = 6 * SECOND
MODEL: Final[str] = "claude-sonnet-4-5-20250929"
FIXTURE_KEY: Final[str] = "pi-sdk-scripted-credential-9f71"
PROMPT: Final[str] = "Produce the fixed witness value."
AMBIENT: Final[str] = "PI_DISCOVERY_CANARY_4ccbd"
MODEL_BYTES: Final[int] = 256 * 1024
BASH_CALL_ID: Final[str] = "toolu_scripted_0"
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


@pytest.fixture
def copied_stage(stage_path: Path, tmp_path: Path) -> Generator[Path]:
    with TemporaryDirectory(dir=tmp_path.resolve()) as directory:
        yield shutil.copytree(stage_path, Path(directory) / "stage")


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


@pytest.mark.asyncio
async def test_pi_sdk_uses_closed_session_and_reaps(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    reaper = ReceiptReaper()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture, reaper=reaper) as gate,
    ):
        original_entries = frozenset(tmp_path.rglob("*"))
        await gate.start(peer.origin)
        registration = gate.owner.registration
        assert registration is not None
        assert peer.requests == []
        with pytest.raises(BridgeRefused) as used:
            await gate.start(peer.origin)
        assert used.value.code == "protocol"
        await gate.assert_grant_reuse_refused(peer.origin)
        assert gate.owner.registration is registration
        assert kora_capture.scope.registered_count() == 0
        await gate.key(kora_capture)
        assert peer.requests == []

        def unexpected_resolution() -> SecretValue:
            raise AssertionError("a consumed credential phase cannot resolve a key")

        with pytest.raises(BridgeRefused) as replayed:
            await gate.credential(unexpected_resolution)
        assert replayed.value.code == "protocol"
        reader = NativeIdentityReader(clock=gate.clock)
        arguments = reader.arguments(gate.pid)
        environment = native_environment(gate.pid) if sys.platform == "linux" else None
        transport = gate.streams[1].transport
        assert isinstance(transport, asyncio.Transport)

        async with asyncio.TaskGroup() as tasks:
            transport.pause_reading()
            try:
                pending = tasks.create_task(gate.prompt(PROMPT))
                await gate.wait_for_terminal_exit()
            finally:
                transport.resume_reading()
        assert pending.result() == "done"
        assert gate.owner.registration is registration
        assert gate.owner.returncode is None
        assert reaper.receipts == []
        assert not gate.closed
        result = await gate.release(natural=True)

        assert result == 0
        assert reaper.receipts == [registration.process.pid]
        gate.assert_reaped()
        assert len(peer.requests) == 1
        (request,) = peer.requests
        assert request.line == "POST /v1/messages?beta=true HTTP/1.1"
        assert request.authorized
        assert request.document["model"] == MODEL
        assert request.document["stream"] is True
        assert request.document.get("tools", []) == []
        assert request.document["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": PROMPT}]}
        ]
        assert "<addendum>" not in model_system_text(request.document)
        assert AMBIENT not in repr(request.document)
        assert FIXTURE_KEY not in repr(request.document)
        assert FIXTURE_KEY not in repr(gate.recipe)
        diagnostics = kora_capture.finish()
        assert [
            record["outcome"]
            for record in diagnostics
            if record.get("event") == "runtime.local.pi_session"
        ] == ["activated", "released"]
        assert all(
            sensitive not in repr(diagnostics)
            for sensitive in (FIXTURE_KEY, PROMPT, str(gate.checkout.path), AMBIENT)
        )
        assert arguments == tuple(os.fsencode(value) for value in gate.recipe.argv)
        if sys.platform == "linux":
            assert environment == frozenset(
                os.fsencode(f"{item.name}={item.value}")
                for item in gate.recipe.environment
            ).union({b""})
        assert frozenset(tmp_path.rglob("*")) == original_entries
        assert all(
            FIXTURE_KEY.encode() not in file.read_bytes()
            for file in tmp_path.rglob("*")
            if file.is_file()
        )


@pytest.mark.asyncio
async def test_pi_sdk_refuses_foreign_credential_scope(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    foreign_scope = SecretScope(kora_capture.diagnostics)
    try:
        async with (
            model_peer() as peer,
            witness(installation, tmp_path, capture=kora_capture) as gate,
        ):
            await gate.start(peer.origin)
            with pytest.raises(BridgeRefused) as foreign:
                await gate.credential(
                    lambda: foreign_scope.admit("different-pi-fixture-scope")
                )
            assert foreign.value.code == "protocol"
            assert gate.stopped
            await until(lambda: gate.closed)
            gate.assert_reaped()
            assert kora_capture.scope.registered_count() == 0
            assert peer.requests == []
    finally:
        foreign_scope.release()


@pytest.mark.asyncio
async def test_pi_sdk_refuses_replaced_role_before_launch(
    installation: PiInstallation, tmp_path: Path
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        role = tmp_path / "role"
        displaced = tmp_path / "displaced-role"
        role.rename(displaced)
        role.mkdir(mode=0o700)
        try:
            with pytest.raises(BoundCheckoutError) as refused:
                await gate.start(peer.origin)
            assert refused.value.reason is CheckoutFailure.IDENTITY
            with pytest.raises(BridgeRefused):
                _ = gate.owner
            assert await gate.release(natural=False) is None
        finally:
            role.rmdir()
            displaced.rename(role)
        assert gate.closed
        assert peer.connections == 0
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_sdk_standard_owner_refuses_verified_witness(
    installation: PiInstallation,
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
) -> None:
    async with witness(installation, tmp_path) as gate:
        gate.assert_standard_installation_refused(mcp_witness_installation)


@pytest.mark.asyncio
async def test_pi_sdk_refuses_replaced_checkout_before_key(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        original = gate.checkout.path
        original.rename(original.with_name("previous"))
        original.mkdir(mode=0o700)

        with pytest.raises(BoundCheckoutError):
            await gate.key(kora_capture)
        await gate.release(natural=False)

        gate.assert_reaped()
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_sdk_cancelled_exchange_settles_original_session(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer(hold=True) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        registration = gate.owner.registration
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                await peer.received.wait()
            prompt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await prompt

            assert gate.stopped
            assert gate.owner.registration is registration
            await until(lambda: gate.closed)
            gate.assert_reaped()
            assert len(peer.requests) == 1
        finally:
            if not prompt.done():
                await cancel_task(prompt)


@pytest.mark.asyncio
async def test_pi_sdk_stop_interrupts_blocked_provider_body(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer(hold=True) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()

        await gate.release(natural=False)
        with pytest.raises(BridgeRefused):
            await prompt

        gate.assert_reaped()
        assert len(peer.requests) == 1


@pytest.mark.asyncio
async def test_pi_sdk_does_not_forward_redirect(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with model_peer() as destination:
        async with (
            model_peer(redirect=destination.origin) as selected,
            witness(installation, tmp_path, capture=kora_capture) as gate,
        ):
            await gate.start(selected.origin)
            await gate.key(kora_capture)

            with pytest.raises(BridgeRefused) as failure:
                await gate.prompt(PROMPT)
            result = await gate.release(natural=True)

            assert failure.value.code == "prompt"
            assert result == 1
            gate.assert_reaped()
            assert len(selected.requests) == 1
            assert destination.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("over_limit", [False, True], ids=["under-limit", "over-limit"])
async def test_pi_sdk_caps_valid_cumulative_provider_body(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    over_limit: bool,
) -> None:
    async with (
        model_peer(padding_records=88 if over_limit else 86) as selected,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(selected.origin)
        await gate.key(kora_capture)

        if over_limit:
            with pytest.raises(BridgeRefused) as failure:
                await gate.prompt(PROMPT)
            assert failure.value.code == "prompt"
        else:
            assert await gate.prompt(PROMPT) == "done"
        result = await gate.release(natural=True)

    assert result == int(over_limit)
    assert len(selected.requests) == 1
    gate.assert_reaped()


@pytest.mark.parametrize("replacement", ["changed", "symlink", "late"])
def test_pi_installation_refuses_changed_entry(
    stage_path: Path, copied_stage: Path, replacement: str
) -> None:
    entry = copied_stage / "installed/bridge/dist/bridge.js"
    clock = SystemClock()
    cutoff_ns = clock.monotonic_ns() + 15 * SECOND
    admission = (
        verify_pi_installation(copied_stage, cutoff_ns, clock)
        if replacement == "late"
        else None
    )
    if replacement in ("changed", "late"):
        entry.write_bytes(b"refused")
    else:
        entry.unlink()
        entry.symlink_to(stage_path / "installed/bridge/dist/bridge.js")
    check = (
        partial(verify_pi_installation, copied_stage, cutoff_ns, clock)
        if admission is None
        else partial(admission.recheck, cutoff_ns, clock)
    )

    with pytest.raises(InstallationRefused, match="pi_installation_refused"):
        check()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_text", [False, True], ids=["empty", "frame-limit"])
async def test_pi_sdk_applies_prompt_append_without_changing_user_text(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    include_text: bool,
) -> None:
    user_text = '/fixture-template "déjà"\nKeep this user text literal.'
    append = ""
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        if include_text:
            user_text += "u" * (MAX_PROMPT_BYTES - len(user_text.encode()))
            assert len(user_text.encode()) == MAX_PROMPT_BYTES
            append = 'Fixture configuration: "Привет"\n'
            encoded = private_pi_frame(
                gate, "prompt", text=user_text, system_prompt_append=append
            )
            append += "x" * (MAX_FRAME_BYTES - len(encoded))
            assert (
                len(
                    private_pi_frame(
                        gate, "prompt", text=user_text, system_prompt_append=append
                    )
                )
                == MAX_FRAME_BYTES
            )
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)
        assert peer.requests == []
        assert await gate.prompt(user_text, system_prompt_append=append) == "done"
        assert gate.owner.registration is registration
        assert await gate.release(natural=True) == 0
        gate.assert_reaped()

    (request,) = peer.requests
    assert request.authorized
    assert request.document.get("tools", []) == []
    assert request.document["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": user_text}]}
    ]
    rendered = model_system_text(request.document)
    assert "You are a coding assistant running inside pi," in rendered
    assert user_text not in rendered
    assert rendered.count("<addendum>") == int(include_text)
    if include_text:
        assert f"<addendum>\n{append}\n</addendum>" in rendered
        assert "Fixture configuration:" not in repr(kora_capture.finish())


def model_system_text(document: JsonObject) -> str:
    system = document["system"]
    assert isinstance(system, list)
    instructions: list[str] = []
    for block in system:
        assert isinstance(block, dict)
        assert block.get("type") == "text"
        text = block["text"]
        assert isinstance(text, str)
        instructions.append(text)
    return "\n".join(instructions)


def private_pi_frame(gate: PiGate, kind: str, /, **fields: str) -> bytes:
    return (
        json.dumps(
            {"kind": kind, "nonce": gate.nonce, **fields},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


async def activate_private_pi_frame(
    gate: PiGate, kind: str, reply: str, /, **fields: str
) -> bytes:
    reader, writer = gate.streams
    challenge = new_operation_id()
    activate = private_pi_frame(gate, "activate", challenge=challenge)
    writer.write(private_pi_frame(gate, kind, **fields) + activate)
    async with asyncio.timeout(5):
        await writer.drain()
        response = decode_strict_json(await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1)
    assert response == {"kind": reply, "nonce": gate.nonce, "challenge": challenge}
    return activate


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["credential-in-append", "frame-overflow", "user-text-overflow"]
)
async def test_pi_sdk_refuses_invalid_prompt_append(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        user_text = PROMPT
        append = ""
        if reason == "credential-in-append":
            append = f'Fixture configuration: "{FIXTURE_KEY}"\n'
        elif reason == "frame-overflow":
            user_text = '"é"\n'
            encoded = private_pi_frame(
                gate, "prompt", text=user_text, system_prompt_append=append
            )
            newlines, remainder = divmod(MAX_FRAME_BYTES + 1 - len(encoded), 2)
            user_text += "\n" * newlines + "x" * remainder
            assert len(user_text.encode()) <= MAX_PROMPT_BYTES
            assert (
                len(private_pi_frame(gate, "prompt", text=user_text)) <= MAX_FRAME_BYTES
            )
            assert (
                len(
                    private_pi_frame(
                        gate, "prompt", text=user_text, system_prompt_append=append
                    )
                )
                == MAX_FRAME_BYTES + 1
            )
        else:
            user_text = "é" + "u" * (MAX_PROMPT_BYTES - 1)
            assert len(user_text.encode()) == MAX_PROMPT_BYTES + 1
            assert (
                len(
                    private_pi_frame(
                        gate, "prompt", text=user_text, system_prompt_append=append
                    )
                )
                < MAX_FRAME_BYTES
            )
        with pytest.raises(BridgeRefused) as refused:
            await gate.prompt(user_text, system_prompt_append=append)
        assert str(refused.value) == "pi_bridge_refused"
        assert refused.value.code == (
            "prompt" if reason == "credential-in-append" else "protocol"
        )
        await gate.release(natural=False)
        gate.assert_reaped()
    assert peer.connections == 0
    assert peer.requests == []
    assert FIXTURE_KEY not in repr(kora_capture.finish())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["credential", "bash-prompt", "frame-overflow"])
async def test_pi_sdk_refuses_misplaced_append_at_native_boundary(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, phase: str
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        if phase == "bash-prompt":
            await gate.connect()
            await activate_private_pi_frame(
                gate,
                "init",
                "ready",
                origin=peer.origin,
                model=MODEL,
                profile="bash",
                cutoff=str(gate.cutoff_ns),
            )
        else:
            await gate.start(peer.origin)
        reader, writer = gate.streams
        key = kora_capture.scope.admit(FIXTURE_KEY).reveal()
        if phase == "credential":
            record = private_pi_frame(
                gate, "credential", key=key, system_prompt_append=""
            )
        else:
            await activate_private_pi_frame(
                gate, "credential", "credential_ready", key=key
            )
            append = ""
            if phase == "frame-overflow":
                encoded = private_pi_frame(
                    gate, "prompt", text=PROMPT, system_prompt_append=append
                )
                append = "x" * (MAX_FRAME_BYTES + 1 - len(encoded))
            record = private_pi_frame(
                gate, "prompt", text=PROMPT, system_prompt_append=append
            )
        writer.write(record)
        async with asyncio.timeout(5):
            await writer.drain()
            failure = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        assert isinstance(failure, dict)
        assert failure.get("kind") == "failure"
        assert failure.get("code") == "protocol"
        assert await gate.release(natural=True) == 1
        gate.assert_reaped()
    assert peer.connections == 0
    assert peer.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        b"{\n",
        b"x" * MAX_FRAME_BYTES + b"\n",
        b'{"kind":"stop","nonce":"00000000000000000000000000000000"}\n',
    ],
    ids=["malformed", "oversized", "uncorrelated"],
)
async def test_pi_sdk_refuses_bad_control_before_key(
    installation: PiInstallation, tmp_path: Path, record: bytes
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        await gate.start(peer.origin)
        reader, writer = gate.streams

        writer.write(record)
        async with asyncio.timeout(5):
            await writer.drain()
            failure = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        result = await gate.release(natural=True)

        assert isinstance(failure, dict)
        challenge = failure.pop("challenge")
        assert isinstance(challenge, str)
        assert len(challenge) == 32
        assert failure == {"kind": "failure", "nonce": gate.nonce, "code": "protocol"}
        assert result == 1
        gate.assert_reaped()
        assert peer.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("activation", ["eof", "malformed", "stale"])
async def test_pi_sdk_refuses_unactivated_prompt(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    activation: str,
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        reader, writer = gate.streams
        key = kora_capture.scope.admit(FIXTURE_KEY).reveal()
        activate = await activate_private_pi_frame(
            gate, "credential", "credential_ready", key=key
        )
        prompt = private_pi_frame(
            gate, "prompt", text=PROMPT, system_prompt_append='Only after "activate".\n'
        )
        proof = {"eof": b"", "malformed": b'{"kind":"activate"}\n', "stale": activate}

        writer.write(prompt + proof[activation])
        writer.write_eof()
        async with asyncio.timeout(5):
            failure = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        result = await gate.release(natural=True)

    assert isinstance(failure, dict)
    assert failure.get("code") == ("stopped" if activation == "eof" else "protocol")
    assert failure.get("kind") == "failure"
    assert peer.connections == 0
    assert peer.requests == []
    assert result == 1
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_exit", [False, True], ids=["live-read", "after-exit"])
async def test_pi_sdk_refuses_failed_startup(
    installation: PiInstallation, tmp_path: Path, after_exit: bool
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        files = FixtureFiles(tmp_path)
        channel = await gate.connect()
        transport = gate.streams[1].transport
        assert isinstance(transport, asyncio.Transport)

        async def observe_refusal() -> str:
            with pytest.raises(BridgeRefused) as failure:
                await channel.initialize(peer.origin, "fixture-model-not-in-catalog")
            return failure.value.code

        if after_exit:
            async with asyncio.TaskGroup() as tasks:
                transport.pause_reading()
                try:
                    pending = tasks.create_task(observe_refusal())
                    await gate.wait_for_terminal_exit()
                finally:
                    transport.resume_reading()
            code = pending.result()
        else:
            code = await observe_refusal()
        result = await gate.release(natural=True)

        files.assert_unchanged()

    assert code == "startup"
    assert result == 1
    gate.assert_reaped()
    assert peer.requests == []
    assert not (tmp_path / "role").exists()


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


@pytest.mark.asyncio
async def test_pi_sdk_cutoff_after_activation_settles_original_session(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = ReceiptWaitClock()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        channel = await gate.connect()
        registration = gate.owner.registration
        assert registration is not None
        clock.observe(gate.cutoff_ns)
        clock.expire()
        with pytest.raises(BridgeRefused) as expired:
            await channel.initialize(peer.origin, MODEL)
        assert expired.value.code == "deadline"
        assert gate.stopped
        assert gate.owner.registration is registration
        await until(lambda: gate.closed)
        gate.assert_reaped()
        assert peer.connections == 0
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_receipt_reports_cutoff_during_checkout_verification(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = ReceiptWaitClock()
    revoked: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    async with witness(installation, tmp_path, clock=clock) as gate:
        await gate.connect()
        clock.observe(gate.cutoff_ns)
        clock.expire_after_next_sample()

        with pytest.raises(BridgeRefused) as failure:
            await gate.require_final_binding(revoked)
        await gate.release(natural=False)

    assert failure.value.code == "deadline"
    gate.assert_reaped()


@dataclass
class ReceiptChildWatch:
    watch: KernelChildWatch
    closed: bool = False

    @property
    def changed(self) -> asyncio.Future[None]:
        return self.watch.changed

    def close(self) -> None:
        self.watch.close()
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["natural", "stop", "deadline", "cancel"])
async def test_pi_receipt_waits_for_original_owned_exit(
    installation: PiInstallation, tmp_path: Path, ending: str
) -> None:
    clock = ReceiptWaitClock()
    revoked: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    watches: list[ReceiptChildWatch] = []
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        await gate.connect()
        registration = gate.owner.registration
        assert registration is not None
        probe, _ = native_direct_child_wait()

        def watch_original(pid: int) -> ChildWatch:
            assert pid == registration.process.pid
            watch = ReceiptChildWatch(KernelChildWatch(pid))
            watches.append(watch)
            return watch

        if probe is None:
            wait_for_binding = gate.wait_for_receipt_exit(revoked)
        else:
            assert probe.read(registration) is Readiness.NOT_READY
            wait_for_binding = gate.wait_for_final_binding(
                registration, revoked, probe, watch_original
            )
        clock.observe(gate.cutoff_ns)
        pending = asyncio.create_task(wait_for_binding)
        try:
            async with asyncio.timeout(5):
                await clock.entered.wait()
                gate.require_binding()
                assert not pending.done()
                assert len(watches) == int(probe is not None)
                assert all(not watch.closed for watch in watches)
                assert gate.owner.returncode is None

                if ending == "natural":
                    reader, writer = gate.streams
                    challenge = new_operation_id()
                    frames: tuple[JsonObject, ...] = (
                        {
                            "kind": "init",
                            "nonce": gate.nonce,
                            "origin": peer.origin,
                            "model": "fixture-model-not-in-catalog",
                        },
                        {
                            "kind": "activate",
                            "nonce": gate.nonce,
                            "challenge": challenge,
                        },
                    )
                    writer.write(
                        b"".join(canonical_bytes(frame) + b"\n" for frame in frames)
                    )
                    await writer.drain()
                    failure_frame = decode_strict_json(
                        await reader.readline(), MAX_FRAME_BYTES, 1
                    )
                    assert failure_frame == {
                        "kind": "failure",
                        "nonce": gate.nonce,
                        "challenge": challenge,
                        "code": "startup",
                    }
                    await pending
                elif ending == "cancel":
                    assert all(not watch.changed.done() for watch in watches)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    gate.require_binding()
                    assert all(
                        watch.closed and watch.changed.cancelled() for watch in watches
                    )
                else:
                    if ending == "stop":
                        revoked.set_result(None)
                        gate.stop()
                    else:
                        clock.expire()
                    with pytest.raises(BridgeRefused) as failure:
                        await pending
                    assert failure.value.code == (
                        "closed" if ending == "stop" else "deadline"
                    )
        finally:
            if not pending.done():
                await cancel_task(pending)

        assert gate.owner.registration == registration
        if ending != "stop":
            assert gate.owner.returncode is None
        assert all(watch.closed and watch.changed.done() for watch in watches)
        exit_status = await gate.release(natural=ending == "natural")

    if ending == "natural":
        assert exit_status == 1
    assert peer.requests == []
    gate.assert_reaped()
    assert not (tmp_path / "role").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_key", [False, True], ids=["before-key", "before-prompt"])
async def test_pi_sdk_stop_fences_admission(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, with_key: bool
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        if with_key:
            await gate.key(kora_capture)
        action = (
            partial(gate.prompt, PROMPT)
            if with_key
            else partial(gate.key, kora_capture)
        )

        gate.stop()
        assert not gate.owner.closed
        with pytest.raises(BridgeRefused, match="pi_bridge_refused") as failure:
            await action()
        await gate.release(natural=False)

    assert failure.value.code == "stopped"
    gate.assert_reaped()
    assert peer.requests == []


class PiCleanupClock(StepClock):
    def __init__(self) -> None:
        super().__init__()
        self._real_start_ns: int | None = None

    def run_remaining_cleanup_in_real_time(self) -> None:
        if self._real_start_ns is None:
            self.advance(PROCESS_CLEANUP_NS)
            self._real_start_ns = time.monotonic_ns()

    def monotonic_ns(self) -> int:
        current = super().monotonic_ns()
        if self._real_start_ns is not None:
            current += time.monotonic_ns() - self._real_start_ns
        return current

    async def sleep_until(self, deadline_ns: int) -> None:
        if self._real_start_ns is None:
            await super().sleep_until(deadline_ns)
        else:
            while (remaining := deadline_ns - self.monotonic_ns()) > 0:
                await asyncio.sleep(remaining / SECOND)


def kill_unreleased_gate(gate: PiGate) -> None:
    if isinstance(gate.clock, PiCleanupClock):
        gate.clock.run_remaining_cleanup_in_real_time()
    if not gate.owner.closed:
        gate.owner.signal(
            signal.SIGKILL, gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
        )


@asynccontextmanager
async def paused_pi_gate(gate: PiGate) -> AsyncGenerator[None]:
    try:
        pid = gate.pid
        gate.require_binding()
        deadline = time.monotonic() + 5

        def observe_stop() -> bool:
            remaining = deadline - time.monotonic()
            assert remaining > 0
            gate.require_binding()
            state = subprocess.run(
                ("/bin/ps", "-p", str(pid), "-o", "state="),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
                timeout=remaining,
            )
            gate.require_binding()
            return state.stdout.strip().startswith("T")

        os.kill(pid, signal.SIGSTOP)
        async with asyncio.timeout(5):
            await until(observe_stop)
        yield
    finally:
        if not gate.closed:
            kill_unreleased_gate(gate)


@pytest.mark.asyncio
async def test_pi_sdk_stop_escalates_while_natural_release_is_pending(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = PiCleanupClock()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration
        async with paused_pi_gate(gate), asyncio.TaskGroup() as tasks:
            settling = tasks.create_task(gate.release(natural=True))
            try:
                await until(
                    lambda: (
                        gate.stopped
                        and any(not waiter.done() for _, waiter in clock.sleepers)
                    )
                )
                assert not settling.done()
                clock.advance(PROCESS_CLEANUP_NS - SECOND)
                gate.stop()
                await until(
                    lambda: any(
                        deadline > clock.monotonic_ns() and not waiter.done()
                        for deadline, waiter in clock.sleepers
                    )
                )
                clock.advance(2 * SECOND)
                await until(settling.done)
            finally:
                if not settling.done():
                    kill_unreleased_gate(gate)
        assert settling.result() == -signal.SIGKILL
        assert gate.owner.registration is registration
        assert peer.requests == []
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_retries_observation_after_original_release_timeout(
    installation: PiInstallation, tmp_path: Path
) -> None:
    clock = PiCleanupClock()
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, clock=clock) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration

        async def expire_original_release() -> None:
            with pytest.raises(ChannelError) as timed_out:
                await gate.release(natural=False)
            assert timed_out.value.reason is ChannelFailure.DEADLINE

        async with paused_pi_gate(gate):
            async with asyncio.TaskGroup() as tasks:
                expired = tasks.create_task(expire_original_release())
                try:
                    await until(
                        lambda: any(not waiter.done() for _, waiter in clock.sleepers)
                    )
                    clock.advance(PROCESS_CLEANUP_NS)
                    await until(expired.done)
                finally:
                    if not expired.done():
                        kill_unreleased_gate(gate)
            assert not gate.closed
            assert gate.owner.registration is registration
            async with asyncio.timeout(5):
                await gate.owner.wait_exit(clock.monotonic_ns() + PROCESS_CLEANUP_NS)
            async with asyncio.TaskGroup() as tasks:
                release = tasks.create_task(gate.release(natural=False))
                try:
                    await until(release.done)
                finally:
                    if not release.done():
                        kill_unreleased_gate(gate)
            assert release.result() == -signal.SIGKILL
        gate.assert_reaped()
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_sdk_lost_terminal_keeps_original_process_owner(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    send_response = asyncio.Event()
    async with (
        model_peer(response_gate=send_response) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()

        gate.stop()
        send_response.set()
        with pytest.raises(BridgeRefused) as failure:
            await prompt
        await gate.release(natural=False)

    assert failure.value.code == "closed"
    gate.assert_reaped()
    assert len(peer.requests) == 1


@pytest.mark.asyncio
async def test_pi_sdk_refuses_terminal_after_checkout_replacement(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    send_response = asyncio.Event()
    async with (
        model_peer(response_gate=send_response) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        pending = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()

        original = gate.checkout.path
        original.rename(original.with_name("previous-checkout"))
        original.mkdir()
        send_response.set()
        with pytest.raises(BoundCheckoutError):
            await pending
        result = await gate.release(natural=True)

    assert len(peer.requests) == 1
    assert peer.requests[0].authorized
    assert result == 0
    (row,), usage = gate.usage()
    assert row.input_tokens == 12
    assert row.output_tokens == 4
    assert usage.completeness == "partial"
    assert usage.observation_gap
    gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_abrupt_exit_leaves_no_fixture_files(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer(hold=True) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        files = FixtureFiles(tmp_path)
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        async with asyncio.timeout(5):
            await peer.received.wait()
        assert len(peer.requests) == 1
        assert peer.requests[0].authorized
        gate.require_binding()

        os.kill(gate.pid, signal.SIGKILL)
        with pytest.raises(BridgeRefused) as failure:
            await prompt
        result = await gate.release(natural=True)

        assert failure.value.code == "closed"
        assert result == -signal.SIGKILL
        files.assert_unchanged()
        assert FIXTURE_KEY not in repr(kora_capture.finish())
        gate.assert_reaped()
        assert len(peer.requests) == 1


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


@pytest.mark.asyncio
@pytest.mark.parametrize("expire", [False, True], ids=["stop", "cutoff"])
async def test_pi_bridge_closes_with_pending_control_write(
    kora_capture: Capture, expire: bool
) -> None:
    clock = StepClock()
    async with prepared_channel(kora_capture, clock) as (channel, _, peer, _):
        peer_reader, peer_writer = peer
        transport = peer_writer.transport
        assert isinstance(transport, asyncio.Transport)
        transport.pause_reading()
        pending = asyncio.create_task(channel.prompt("x" * 32_768))
        async with asyncio.timeout(5):
            await clock.waiting.wait()

        if expire:
            clock.advance(5 * SECOND)
        else:
            channel.revoke()
        with pytest.raises(BridgeRefused) as failure:
            await pending
        transport.resume_reading()
        async with asyncio.timeout(5):
            partial_frame = await peer_reader.read()

    assert failure.value.code == ("deadline" if expire else "closed")
    assert partial_frame.startswith(b'{"kind":"prompt"')
    assert b"\n" not in partial_frame


@pytest.mark.asyncio
async def test_pi_bridge_refuses_resumed_write_after_checkout_replacement(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    clock = StepClock()
    async with (
        model_peer() as model,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(model.origin)
        async with prepared_channel(
            kora_capture, clock, gate.require_binding, gate.recheck_installation
        ) as (channel, _, peer, _):
            transport = peer[1].transport
            assert isinstance(transport, asyncio.Transport)
            transport.pause_reading()
            pending = asyncio.create_task(channel.prompt("x" * 32_768))
            async with asyncio.timeout(5):
                await clock.waiting.wait()

            original = gate.checkout.path
            original.rename(original.with_name("previous-checkout"))
            original.mkdir()
            transport.resume_reading()
            with pytest.raises(BoundCheckoutError):
                await pending
            async with asyncio.timeout(5):
                partial_frame = await peer[0].read()
        await gate.release(natural=False)

    assert partial_frame.startswith(b'{"kind":"prompt"')
    assert b"\n" not in partial_frame
    assert model.requests == []
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["closed", "deadline"])
@pytest.mark.parametrize(
    "buffered", ["terminal", "malformed", "oversized", "incomplete"]
)
async def test_pi_bridge_preserves_stop_cause_for_buffered_reply(
    kora_capture: Capture,
    stop: str,
    buffered: str,
) -> None:
    clock = StepClock()
    async with prepared_channel(kora_capture, clock) as (
        channel,
        reader,
        peer,
        _,
    ):
        pending = asyncio.create_task(channel.prompt(PROMPT))
        async with asyncio.timeout(5):
            challenge = await control_challenge(peer[0], "prompt")
        with pytest.raises(BridgeRefused) as duplicate:
            await channel.prompt(PROMPT)

        payload = {
            "terminal": bridge_reply("terminal", challenge),
            "malformed": b"{\n",
            "oversized": b"x" * (MAX_FRAME_BYTES + 1),
            "incomplete": b"{",
        }[buffered]
        reader.feed_data(payload)
        if buffered == "incomplete":
            reader.feed_eof()
        if stop == "closed":
            channel.revoke()
        else:
            clock.advance(5 * SECOND)
        with pytest.raises(BridgeRefused) as stopped:
            await pending

    assert duplicate.value.code == "protocol"
    assert stopped.value.code == stop


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stop", "deadline", "cancel"])
async def test_pi_bridge_interrupts_pending_final_binding(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, ending: str
) -> None:
    clock = StepClock()
    receipt_started, receipt_settled = asyncio.Event(), asyncio.Event()
    cutoff_ns = clock.monotonic_ns() + 5 * SECOND
    async with (
        model_peer() as model,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(model.origin)

        async def hold_receipt(revoked: asyncio.Future[None]) -> None:
            gate.require_binding()
            receipt_started.set()
            try:
                if ending == "deadline":
                    await clock.sleep_until(cutoff_ns)
                else:
                    await asyncio.shield(revoked)
            finally:
                receipt_settled.set()

        async with prepared_channel(
            kora_capture, clock, require_final_binding=hold_receipt
        ) as (channel, _, peer, _):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(peer[0], "prompt")
                peer[1].write(bridge_reply("terminal", challenge))
                await peer[1].drain()
                peer[1].write_eof()
                await receipt_started.wait()

                if ending == "cancel":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    if ending == "deadline":
                        clock.advance(5 * SECOND)
                    else:
                        channel.revoke()
                    with pytest.raises(BridgeRefused) as failure:
                        await pending
                    assert failure.value.code == (
                        "deadline" if ending == "deadline" else "closed"
                    )
                assert await peer[0].read() == b""
        await gate.release(natural=False)

    assert receipt_settled.is_set()
    assert model.requests == []
    gate.assert_reaped()


class ReadTimerLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.offset: float = 0.0

    def time(self) -> float:
        return super().time() + self.offset


@pytest.mark.parametrize("revoked", [False, True], ids=["deadline", "revoked"])
def test_pi_bridge_read_timer_preserves_latched_stop(
    kora_capture: Capture,
    revoked: bool,
) -> None:
    loop = ReadTimerLoop()

    async def exercise() -> str:
        async with prepared_channel(kora_capture, StepClock()) as (channel, _, peer, _):

            def expire_read_timer() -> None:
                if revoked:
                    channel.revoke()
                loop.offset = 6.0

            pending = loop.create_task(channel.prompt(PROMPT))
            loop.call_soon(expire_read_timer)
            with pytest.raises(BridgeRefused) as stopped:
                await pending
            async with asyncio.timeout(5):
                await control_challenge(peer[0], "prompt")
            return stopped.value.code

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        cause = runner.run(exercise())

    assert cause == ("closed" if revoked else "deadline")


@pytest.mark.asyncio
async def test_pi_bridge_refuses_unsolicited_terminal(kora_capture: Capture) -> None:
    async with prepared_channel(kora_capture, StepClock()) as (channel, _, peer, key):
        peer[1].write(bridge_reply("terminal", key))
        await peer[1].drain()

        with pytest.raises(BridgeRefused) as failure:
            await channel.prompt(PROMPT)

    assert failure.value.code == "protocol"


@pytest.mark.asyncio
async def test_pi_bridge_holds_activation_until_prompt_data_completes(
    kora_capture: Capture,
) -> None:
    clock = StepClock()
    refresh_entered, refresh_release = asyncio.Event(), asyncio.Event()

    async def hold_refresh() -> None:
        refresh_entered.set()
        await refresh_release.wait()

    async with prepared_channel(
        kora_capture, clock, recheck_installation=hold_refresh
    ) as (
        channel,
        _,
        peer,
        prior_challenge,
    ):
        peer_reader, peer_writer = peer
        transport = peer_writer.transport
        assert isinstance(transport, asyncio.Transport)
        transport.pause_reading()
        pending = asyncio.create_task(channel.prompt("x" * 32_768))
        try:
            async with asyncio.timeout(5):
                await clock.waiting.wait()
                transport.resume_reading()
                partial_frame = await peer_reader.readexactly(1024)
                await refresh_entered.wait()

                peer_writer.write(bridge_reply("terminal", prior_challenge))
                await peer_writer.drain()
        finally:
            refresh_release.set()
        with pytest.raises(BridgeRefused) as failure:
            await pending

    assert partial_frame.startswith(b'{"kind":"prompt"')
    assert b"challenge" not in partial_frame
    assert b"\n" not in partial_frame
    assert failure.value.code == "protocol"


async def assert_unadmitted_terminal_refused(gate: PiGate) -> None:
    async def assert_prompt_refused() -> None:
        with pytest.raises(BridgeRefused) as failure:
            await gate.prompt(PROMPT)
        assert failure.value.code == "prompt"

    if sys.platform != "darwin":
        await assert_prompt_refused()
        return

    transport = gate.streams[1].transport
    assert isinstance(transport, asyncio.Transport)
    async with asyncio.TaskGroup() as tasks:
        transport.pause_reading()
        try:
            tasks.create_task(assert_prompt_refused())
            await gate.wait_for_terminal_exit()
        finally:
            transport.resume_reading()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_model", "reported_stop"),
    [("different-physical-model", "end_turn"), ("", "end_turn"), (MODEL, "pause_turn")],
    ids=["changed-model", "empty-model", "incomplete-turn"],
)
async def test_pi_sdk_refuses_unadmitted_terminal(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    reported_model: str,
    reported_stop: str,
) -> None:
    async with (
        model_peer(reported_model=reported_model, reported_stop=reported_stop) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        await assert_unadmitted_terminal_refused(gate)
        result = await gate.release(natural=True)

    assert result == 1
    assert len(peer.requests) == 1
    gate.assert_reaped()
    rows, coverage = gate.usage()
    assert coverage.observation_gap
    if reported_model != MODEL:
        assert coverage.completeness == "unavailable"
        assert coverage.observed_at is None
        assert not rows
    else:
        (row,) = rows
        assert row.output_tokens == 1
        assert row.model == MODEL
        assert coverage.completeness == "partial"


@pytest.mark.asyncio
async def test_pi_sdk_stops_during_partial_credential_frame(
    installation: PiInstallation, tmp_path: Path
) -> None:
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        await gate.start(peer.origin)
        reader, writer = gate.streams
        prefix = f'{{"kind":"credential","nonce":"{gate.nonce}","key":"synthetic'

        writer.write(prefix.encode())
        await writer.drain()
        await gate.release(natural=False)

        assert await reader.read() == b""
        assert peer.requests == []
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_gate", [False, True], ids=["live", "os-paused"])
async def test_pi_sdk_cancellation_during_startup_reaps(
    installation: PiInstallation, tmp_path: Path, paused_gate: bool
) -> None:
    started, activate = asyncio.Event(), asyncio.Event()
    async with model_peer() as peer, witness(installation, tmp_path) as gate:
        pending = asyncio.create_task(
            gate.start(peer.origin, barrier=(started, activate))
        )
        async with asyncio.timeout(5):
            await started.wait()

        async with paused_pi_gate(gate) if paused_gate else nullcontext():
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert gate.stopped
            activate.set()
            with pytest.raises(BridgeRefused) as refused:
                await gate.start(peer.origin)
            assert refused.value.code == "stopped"
            status = await gate.release(natural=False)
            if paused_gate:
                assert status in (-signal.SIGTERM, -signal.SIGKILL)

    assert peer.requests == []
    gate.assert_reaped()


class HeldInstallationClock(SystemClock):
    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.resume = threading.Event()
        self._samples_until_walk = 0

    def hold_next_scan(self) -> None:
        self._samples_until_walk = 2

    def monotonic_ns(self) -> int:
        if self._samples_until_walk:
            self._samples_until_walk -= 1
            if self._samples_until_walk == 0:
                self._loop.call_soon_threadsafe(self.entered.set)
                assert self.resume.wait(12)
        return super().monotonic_ns()


@pytest.mark.asyncio
async def test_pi_sdk_cancellation_joins_entered_installation_scan(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    scan_clock = HeldInstallationClock()
    role = tmp_path / "role"
    acquired: asyncio.Future[PiGate] = asyncio.get_running_loop().create_future()
    async with model_peer() as peer:

        async def run_witness() -> None:
            async with witness(
                installation, tmp_path, capture=kora_capture, scan_clock=scan_clock
            ) as gate:
                await gate.start(peer.origin)
                await gate.key(kora_capture)
                acquired.set_result(gate)
                scan_clock.hold_next_scan()
                await gate.prompt(PROMPT)

        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(run_witness())
            try:
                async with asyncio.timeout(5):
                    gate = await acquired
                    await scan_clock.entered.wait()

                registration = gate.owner.registration
                assert registration is not None
                registered = kora_capture.scope.registered_count()
                assert registered > 0
                pending.cancel()
                await gate.owner.wait_exit(gate.clock.monotonic_ns() + 4 * SECOND)
                await gate.clock.sleep_until(
                    gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
                )
                assert gate.stopped
                assert not gate.owner.closed
                assert gate.owner.registration is registration
                assert role.is_dir()
                assert not gate.closed
                assert not kora_capture.scope.released
                assert kora_capture.scope.registered_count() == registered
                assert peer.requests == []
                assert not pending.done()
                pending.cancel()
            finally:
                scan_clock.resume.set()
            with pytest.raises(asyncio.CancelledError):
                await pending

    assert kora_capture.scope.registered_count() == registered
    kora_capture.finish()
    assert kora_capture.scope.registered_count() == 0
    assert peer.requests == []
    assert not role.exists()
    gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_rechecks_installation_before_activation(
    copied_stage: Path, tmp_path: Path, kora_capture: Capture
) -> None:
    root = tmp_path.resolve()
    prepared, activate = asyncio.Event(), asyncio.Event()
    clock = SystemClock()
    saved = verify_pi_installation(
        copied_stage, clock.monotonic_ns() + 15 * SECOND, clock
    )
    async with (
        model_peer() as peer,
        witness(saved, root / "attempt", capture=kora_capture) as gate,
    ):
        pending = asyncio.create_task(
            gate.start(peer.origin, barrier=(prepared, activate))
        )
        async with asyncio.timeout(5):
            await prepared.wait()

        saved.bridge.write_bytes(b"changed")
        activate.set()
        with pytest.raises(InstallationRefused):
            await pending
        await gate.release(natural=False)

    assert kora_capture.scope.registered_count() == 0
    assert peer.requests == []
    gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_sdk_refuses_oauth_shape(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        model_peer() as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        key = "fixture-sk-ant-oat-shape"

        with pytest.raises(BridgeRefused) as failure:
            await gate.key(kora_capture, key)
        await gate.release(natural=True)

    assert failure.value.code == "credential"
    assert peer.requests == []
    assert key not in repr(kora_capture.finish())
    gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fallback", [False, True], ids=["changed-bytes", "ancestor-module"]
)
async def test_pi_sdk_rechecks_staged_authority_before_key(
    copied_stage: Path, tmp_path: Path, kora_capture: Capture, fallback: bool
) -> None:
    root = tmp_path.resolve()
    clock = SystemClock()
    saved = verify_pi_installation(
        copied_stage, clock.monotonic_ns() + 15 * SECOND, clock
    )
    async with (
        model_peer() as peer,
        witness(saved, root / "attempt", capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        if fallback:
            (root / "node_modules").mkdir()
        else:
            saved.bridge.write_text("changed")

        with pytest.raises(InstallationRefused):
            await gate.key(kora_capture)
        await gate.release(natural=False)

    assert kora_capture.scope.registered_count() == 0
    assert peer.requests == []
    gate.assert_reaped()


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


@pytest.mark.asyncio
@pytest.mark.parametrize("bash", [False, True], ids=["one-response", "continued"])
async def test_pi_usage_preserves_attributed_counts_and_order(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, bash: bool
) -> None:
    second = usage_stream(
        end_stream(MODEL),
        b'{"input_tokens":0,"cache_creation_input_tokens":7,"output_tokens":4,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":7,"ephemeral_1h_input_tokens":0}}',
        b'{"input_tokens":null,"output_tokens":4,"output_tokens_details":{"thinking_tokens":0}}',
    )
    first = usage_stream(
        requested_bash("printf once > effects"),
        b'{"input_tokens":8,"cache_read_input_tokens":0,"cache_creation_input_tokens":3,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":1,"ephemeral_1h_input_tokens":2}}',
        b'{"output_tokens":24,"output_tokens_details":{"thinking_tokens":1}}',
    )
    async with model_peer(responses=(first, second) if bash else (second,)) as peer:
        if bash:
            peer.continuation_gate = asyncio.Event()
            async with bash_witness(installation, tmp_path, kora_capture) as owner:
                gate = owner.gate
                await gate.start(peer.origin)
                await gate.key(kora_capture)
                prompt = asyncio.create_task(gate.prompt(PROMPT))
                try:
                    async with asyncio.timeout(5):
                        await peer.continuing.wait()
                        (initial,), live = gate.usage()
                        assert initial.observation_id == f"pi-{gate.nonce}-1-1"
                        assert initial.observation_sequence == 1
                        assert initial.input_tokens == 8
                        assert initial.output_tokens == 24
                        assert initial.cached_input_tokens == 0
                        assert "cached_input_tokens" in initial.known_token_fields
                        assert live.completeness == initial.completeness == "partial"
                        peer.continuation_gate.set()
                        assert await prompt == "done"
                finally:
                    if not prompt.done():
                        await cancel_task(prompt)
                (provisional,), live = gate.usage()
                assert live.completeness == provisional.completeness == "partial"
                assert await gate.release(natural=True) == 0
                assert owner.dispatches == 1
                assert (gate.checkout.path / "effects").read_text() == "once"
        else:
            async with witness(installation, tmp_path, capture=kora_capture) as gate:
                await gate.start(peer.origin)
                await gate.key(kora_capture)
                assert await gate.prompt(PROMPT) == "done"
                (provisional,), live = gate.usage()
                assert live.completeness == provisional.completeness == "partial"
                assert await gate.release(natural=True) == 0
    gate.assert_reaped()
    (row,), final = gate.usage()
    assert gate.usage()[1] is final
    assert row.completeness == final.completeness == "complete"
    assert not final.attribution_gap
    assert not final.observation_gap
    assert final.observation_sequence != live.observation_sequence
    assert row.observed_at == live.observed_at == final.observed_at
    assert row.basis == "price_table"
    assert row.billing_class == "api_key"
    assert row.reported_usd is None
    assert row.model == MODEL
    assert provisional.observation_id == f"pi-{gate.nonce}-{2 if bash else 1}-1"
    assert provisional.observation_sequence == (4 if bash else 1)
    assert row.observation_id == f"pi-{gate.nonce}-{2 if bash else 1}-settled"
    assert row.observation_sequence == (7 if bash else 6)
    assert gate.usage()[0] == (row,)
    assert row.input_tokens == (8 if bash else 0)
    assert row.output_tokens == (28 if bash else 4)
    assert row.reasoning_tokens == (1 if bash else 0)
    assert row.cache_creation_tokens == (10 if bash else 7)
    assert row.cached_input_tokens == 0
    assert row.known_token_fields == {
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_creation_tokens",
    }
    assert row.cache_creation_by_ttl == (
        {"5m": 8, "1h": 2} if bash else {"5m": 7, "1h": 0}
    )
    assert len(peer.requests) == (2 if bash else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("seen", [False, True], ids=["before-usage", "after-usage"])
async def test_pi_usage_preserves_partial_and_unavailable_evidence(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, seen: bool
) -> None:
    start = end_stream(MODEL).split(b"\n\n", 1)[0] + b"\n\n"
    async with (
        model_peer(hold=True, response_prefix=start if seen else b"") as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        registration = gate.owner.registration
        prompt = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                await peer.responding.wait()
                if seen:
                    await until(lambda: bool(gate.usage()[0]))
                before, coverage = gate.usage()
                assert len(before) == int(seen)
                assert not coverage.observation_gap
                if seen:
                    assert before[0].input_tokens == 12
                    assert before[0].output_tokens == 1
                    assert before[0].observation_sequence == 0
                    assert coverage.completeness == "partial"
                gate.stop()
                with pytest.raises(BridgeRefused) as stopped:
                    await prompt
        finally:
            if not prompt.done():
                await cancel_task(prompt)
        assert stopped.value.code == "closed"
        assert gate.owner.registration == registration
        await gate.release(natural=False)
        gate.assert_reaped()
        after, dropped = gate.usage()
        assert before == after
        assert dropped.observation_gap
        assert not dropped.attribution_gap
        assert dropped.observed_at == coverage.observed_at
        assert dropped.completeness == ("partial" if seen else "unavailable")
        assert dropped.observation_id is not None
        assert dropped.observation_sequence != coverage.observation_sequence
        assert gate.channel is not None
        with pytest.raises(BridgeRefused):
            await gate.channel.prompt(PROMPT)
        assert gate.usage()[1] is dropped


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


@pytest.mark.asyncio
@pytest.mark.parametrize("with_usage", [False, True])
async def test_pi_usage_checks_terminal_binding_after_eof(
    kora_capture: Capture, with_usage: bool
) -> None:
    verified = asyncio.Event()

    async def final_binding(_revoked: asyncio.Future[None]) -> None:
        assert reader.at_eof()
        verified.set()

    async with prepared_channel(
        kora_capture, SystemClock(), require_final_binding=final_binding
    ) as (channel, reader, peer, _):
        assert isinstance(reader, StdioReader)
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(5):
            prompt = tasks.create_task(channel.prompt(PROMPT))
            challenge = await control_challenge(peer[0], "prompt")
            usage = (
                usage_wire(challenge, input_tokens=7)
                + usage_wire(challenge, stage="delta", output_tokens=4)
                + usage_wire(challenge, stage="end")
            )
            frames = (usage if with_usage else b"") + bridge_reply(
                "terminal", challenge
            )
            expected_bytes = reader.received + len(frames)
            peer[1].write(frames)
            await until(lambda: reader.received == expected_bytes)
            assert not verified.is_set()
            assert not prompt.done()
            peer[1].write_eof()
            assert await prompt == "done"
            assert verified.is_set()
            rows, coverage = channel.usage_snapshot()
            assert len(rows) == int(with_usage)
            assert coverage.completeness == ("partial" if with_usage else "unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "model",
        "response",
        "nonce",
        "challenge",
        "duplicate",
        "oversized",
        "closed",
        "duplicate-terminal",
        "counts",
        "empty",
    ],
)
async def test_pi_usage_refuses_unbound_wire_observations(
    kora_capture: Capture, case: str
) -> None:
    async with prepared_channel(kora_capture, SystemClock()) as (channel, _, peer, _):
        prompt = asyncio.create_task(channel.prompt(PROMPT))
        async with asyncio.timeout(5):
            challenge = await control_challenge(peer[0], "prompt")
            empty = case == "empty"
            peer[1].write(
                usage_wire(challenge, observed_at=None)
                if empty
                else usage_wire(challenge, input_tokens=7, output_tokens=4)
            )
            if case == "closed":
                peer[1].write_eof()
            else:
                updates: dict[str, JsonObject] = {
                    "model": {"model": "other-model"},
                    "response": {"response": 2},
                    "nonce": {"nonce": "f" * 32},
                    "challenge": {"challenge": "f" * 32},
                    "duplicate": {"stage": "start", "input_tokens": 200},
                    "oversized": {"output_tokens": "x" * MAX_USAGE_BYTES},
                    "counts": {
                        "input_tokens": 2,
                        "output_tokens": 4.1,
                        "reasoning_tokens": True,
                        "cached_input_tokens": 0,
                    },
                    "empty": {"observed_at": None},
                }
                fields: JsonObject = {"stage": "delta", "output_tokens": 5}
                fields.update(updates.get(case, {}))
                if empty:
                    del fields["output_tokens"]
                peer[1].write(usage_wire(challenge, **fields))
                peer[1].write(
                    usage_wire(
                        challenge,
                        stage="end",
                        **updates.get("empty", {}) if empty else {},
                    )
                )
                peer[1].write(bridge_reply("terminal", challenge))
                if case == "duplicate-terminal":
                    peer[1].write(bridge_reply("terminal", challenge))
                peer[1].write_eof()
            if case in ("empty", "counts"):
                assert await prompt == "done"
            else:
                with pytest.raises(BridgeRefused) as refused:
                    await prompt
                assert refused.value.code == (
                    "closed" if case == "closed" else "protocol"
                )
        rows, coverage = channel.usage_snapshot()
        assert coverage.observation_gap
        assert not coverage.attribution_gap
        if empty:
            assert not rows
            assert coverage.completeness == "unavailable"
            assert coverage.observed_at is None
            assert coverage.observation_id is not None
        else:
            (row,) = rows
            assert row.input_tokens == 7
            assert row.output_tokens == (5 if case == "duplicate-terminal" else 4)
            assert coverage.completeness == row.completeness == "partial"
            assert row.known_token_fields == (
                {"input_tokens", "output_tokens", "cached_input_tokens"}
                if case == "counts"
                else {"input_tokens", "output_tokens"}
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_output", [False, True])
async def test_pi_usage_preserves_revisions_and_refuses_unbound_cache_split(
    kora_capture: Capture, valid_output: bool
) -> None:
    earlier = "2026-11-28T10:11:12.123Z"
    later = "2026-11-28T10:11:12.456Z"
    async with prepared_channel(kora_capture, SystemClock()) as (channel, _, peer, _):
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(5):
            prompt = tasks.create_task(channel.prompt(PROMPT))
            challenge = await control_challenge(peer[0], "prompt")
            peer[1].write(
                usage_wire(
                    challenge, input_tokens=7, output_tokens=4, cache_creation_tokens=2
                )
            )
            await until(lambda: bool(channel.usage_snapshot()[0]))
            (before,), first = channel.usage_snapshot()
            assert not first.observation_gap
            assert (
                before.observed_at.isoformat(timespec="milliseconds").replace(
                    "+00:00", "Z"
                )
                == earlier
            )
            peer[1].write(
                usage_wire(
                    challenge,
                    stage="delta",
                    observed_at=later,
                    cache_creation_tokens=1,
                    cache_5m=1,
                    cache_1h=1,
                    output_tokens=8 if valid_output else 1,
                )
                + usage_wire(
                    challenge,
                    stage="end",
                    observed_at=later if valid_output else earlier,
                )
                + bridge_reply("terminal", challenge)
            )
            peer[1].write_eof()
            assert await prompt == "done"
        (row,), coverage = channel.usage_snapshot()
        assert row.cache_creation_tokens == 2
        assert row.cache_creation_by_ttl is None
        assert row.completeness == coverage.completeness == "partial"
        assert coverage.observation_gap
        if valid_output:
            assert row.output_tokens == 8
            assert row.observation_sequence > before.observation_sequence
            assert row.observation_id != before.observation_id
            assert row.observed_at > before.observed_at
        else:
            assert row == before
        assert coverage.observed_at == row.observed_at


@pytest.mark.asyncio
async def test_pi_usage_refuses_unbound_and_overflowing_observations(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    liable_output = str(MAX_TOKEN - 1).encode()
    stderr_marker = "pi-usage-stderr-marker"
    command = f"printf once > effects; printf {stderr_marker} >&2"
    first = usage_stream(
        requested_bash(command),
        b'{"input_tokens":7,"cache_read_input_tokens":1,"cache_creation_input_tokens":2,"output_tokens":1}',
        b'{"output_tokens":'
        + liable_output
        + b',"input_tokens":2,"cache_creation_input_tokens":1,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":1,"ephemeral_1h_input_tokens":1}}',
    )
    second = usage_stream(
        end_stream(MODEL),
        b'{"input_tokens":1e0,"cache_read_input_tokens":0,'
        b'"cache_creation_input_tokens":1.00000000000000001,"output_tokens":2}',
        b'{"input_tokens":-0,"cache_read_input_tokens":2,"cache_creation_input_tokens":true,'
        b'"output_tokens":2,"output_tokens_details":{"thinking_tokens":1.0}}',
    )
    async with (
        model_peer(responses=(first, second)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as qualification,
    ):
        gate = qualification.gate
        peer.continuation_gate = asyncio.Event()
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(5):
            prompt = tasks.create_task(gate.prompt(PROMPT))
            await peer.continuing.wait()
            (original,), original_coverage = gate.usage()
            assert original.cache_creation_tokens == 2
            assert original.cache_creation_by_ttl is None
            assert original_coverage.observation_gap
            peer.continuation_gate.set()
            assert await prompt == "done"
        assert await gate.release(natural=True) == 0
    gate.assert_reaped()
    (row,), coverage = gate.usage()
    assert qualification.dispatches == 1
    assert len(peer.requests) == 2
    assert row.input_tokens == 7
    assert row.output_tokens == MAX_TOKEN - 1
    assert row.cached_input_tokens == 3
    assert row.cache_creation_tokens == 2
    assert row.reasoning_tokens == 0
    assert row.known_token_fields == {"cached_input_tokens"}
    assert row.observation_sequence == 4
    assert coverage.completeness == row.completeness == "partial"
    assert coverage.observation_gap
    assert not coverage.attribution_gap
    diagnostics = kora_capture.finish()
    assert any(
        record.get("event") == "runtime.local.scoped_shell" for record in diagnostics
    )
    encoded = json.dumps(diagnostics)
    for private in (
        FIXTURE_KEY,
        PROMPT,
        command,
        stderr_marker,
        str(gate.checkout.path),
        "1.00000000000000001",
    ):
        assert private not in encoded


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["", '{"answer":true}', "null", '{"answer":'],
    ids=["empty-blocks", "json-object", "json-null", "malformed-json"],
)
async def test_pi_sdk_preserves_confirmed_terminal_text(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, text: str
) -> None:
    response = terminal_text_stream(text)
    if not text:
        response = leading_block(response, {"type": "text", "text": ""})
    async with (
        model_peer(responses=(response,)) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)

        answer = await gate.prompt(PROMPT)
        result = await gate.release(natural=True)

        assert (answer, result) == (text, 0)
        assert registration is not None
        assert gate.owner.registration == registration
        assert len(peer.requests) == 1
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True], ids=["no-text", "missing-eof"])
async def test_pi_sdk_refuses_unconfirmed_empty_terminal(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    interrupted: bool,
) -> None:
    response = terminal_text_stream("")
    if not interrupted:
        start, _, _, _, *ending = response.split(b"\n\n")
        response = leading_block(
            b"\n\n".join((start, *ending)),
            {"type": "thinking", "thinking": "considered", "signature": "fixture"},
        )
    async with (
        model_peer(responses=(response,), interrupted=interrupted) as peer,
        witness(installation, tmp_path, capture=kora_capture) as gate,
    ):
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)

        await assert_unadmitted_terminal_refused(gate)
        result = await gate.release(natural=True)

        assert result == 1
        assert registration is not None
        assert gate.owner.registration == registration
        assert len(peer.requests) == 1
        gate.assert_reaped()


def pad_with_comments(response: bytes, size: int) -> bytes:
    padding = size - len(response)
    assert padding >= 4
    full, tail = divmod(padding, 3000)
    if tail < 4:
        full -= 1
        tail += 3000
    return (
        (b": " + b"x" * 2996 + b"\n\n") * full
        + b": "
        + b"x" * (tail - 4)
        + b"\n\n"
        + response
    )


@pytest.mark.asyncio
async def test_pi_bash_executes_exact_approved_call_once(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    command = (
        "printf 'one\\n' >> executions; "
        "printf 'shell-output-marker'; "
        "printf 'shell-stderr-marker' >&2; exit 7"
    )
    response = pad_with_comments(requested_bash(command), MODEL_BYTES // 2)
    terminal = pad_with_comments(
        usage_stream(end_stream(MODEL), b"{}", b"{}").replace(
            b'"done"', b'"provider-event-marker"'
        ),
        MODEL_BYTES // 2,
    )
    assert len(response) + len(terminal) == MODEL_BYTES
    async with (
        model_peer(responses=(response, terminal)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        continue_response = asyncio.Event()
        peer.continuation_gate = continue_response
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        registration = gate.owner.registration

        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(gate.prompt(PROMPT))
            try:
                async with asyncio.timeout(5):
                    await peer.continuing.wait()
                gate.require_binding()
                assert registration is not None
                assert gate.owner.registration == registration
                (first_row,), first_usage = gate.usage()
                assert not first_usage.observation_gap
            finally:
                continue_response.set()
        text = pending.result()
        exit_code = await gate.release(natural=True)

        assert (text, exit_code) == ("provider-event-marker", 0)
        (row,), usage = gate.usage()
        assert row.output_tokens == 24
        assert row == first_row
        assert usage.completeness == "partial"
        assert usage.observation_gap
        assert usage.observed_at == first_usage.observed_at
        assert usage.observation_sequence != first_usage.observation_sequence
        gate.assert_reaped()
        assert not witness_.scoped.occupied
        assert (gate.checkout.path / "executions").read_text() == "one\n"
        assert witness_.policy.requests == [
            ToolCallRequest(
                harness="pi",
                tool="Bash",
                tool_use_id=BASH_CALL_ID,
                agent_id=None,
                arguments={"command": command},
                workspace=workspace(gate.checkout.path),
                node_path="graph.node",
            )
        ]
        assert witness_.policy.decisions == [PolicyDecision(True, "allowed")]
        initial, continuation = peer.requests
        assert initial.authorized
        assert continuation.authorized
        assert initial.document["model"] == continuation.document["model"] == MODEL
        assert initial.document["tools"] == continuation.document["tools"]
        advertised = initial.document["tools"]
        assert isinstance(advertised, list)
        assert len(advertised) == 1
        tool = advertised[0]
        assert isinstance(tool, dict)
        assert tool["name"] == "bash"
        assert tool["input_schema"] == {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        }
        expected = '{"exit_code":7,"stdout":"shell-output-marker"}'
        assert witness_.results == [expected]
        assert witness_.dispatches == 1
        assert continuation.document["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": BASH_CALL_ID,
                        "name": "bash",
                        "input": {"command": command},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": BASH_CALL_ID,
                        "content": expected,
                        "is_error": False,
                    }
                ],
            },
        ]
        diagnostics = repr(kora_capture.finish())
        for forbidden in (
            FIXTURE_KEY,
            command,
            "shell-output-marker",
            "shell-stderr-marker",
            "provider-event-marker",
        ):
            assert forbidden not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["namespace", "file-rule", "protected-path"])
async def test_pi_bash_namespace_deny_prevents_launch(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    command = "touch effect" if reason == "namespace" else "touch apply_patch"
    namespace = ("Bash(touch *)",) if reason == "namespace" else ("Edit(effect)",)
    chosen = layers(
        namespace=policy(deny=() if reason == "protected-path" else namespace),
        node=policy(allow=("Bash(touch *)",)),
    )
    protected = ("effect",) if reason == "protected-path" else ()
    async with (
        model_peer(responses=(requested_bash(command),)) as peer,
        bash_witness(
            installation, tmp_path, kora_capture, chosen, protected=protected
        ) as witness_,
    ):
        gate = witness_.gate
        files = FixtureFiles(gate.checkout.path)
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert len(peer.requests) == 1
        assert len(witness_.policy.requests) == 1
        assert witness_.policy.decisions == [
            PolicyDecision(
                False,
                "namespace.deny.0" if reason == "namespace" else "argument_invalid",
            )
        ]
        assert witness_.results == []
        assert witness_.dispatches == 0
        assert not witness_.scoped.occupied
        files.assert_unchanged()
        gate.assert_reaped()


def invalid_bash_response(reason: str, command: str) -> bytes:
    documented = requested_bash(command)
    parts = documented.split(b"\n\n")[:-1]
    start, block, delta, close, stopped, terminal = parts
    match reason:
        case "duplicate-argument":
            parts[2] = delta.replace(
                b'\\"command\\"', b'\\"command\\":\\"touch effect\\",\\"command\\"'
            )
        case "repaired-argument":
            parts[2] = delta.replace(b'}"}', b'"}', 1)
        case "extra-argument":
            parts[2] = delta.replace(b'{\\"command', b'{\\"extra\\":true,\\"command')
        case "duplicate-event-field":
            parts[2] = delta.replace(b'"index":0', b'"index":0,"index":0')
        case "wrong-model":
            parts[0] = start.replace(MODEL.encode(), b"unexpected-model")
        case "duplicate-call":
            parts = [
                start,
                block,
                delta,
                close,
                *(
                    part.replace(b'"index":0', b'"index":1')
                    for part in (block, delta, close)
                ),
                stopped,
                terminal,
            ]
        case "dangling-call":
            parts.remove(close)
        case "unknown-index":
            parts[2] = delta.replace(b'"index":0', b'"index":1')
        case "input-seed":
            parts[1] = block.replace(
                b'"input":{}', b'"input":{"command":"touch effect"}'
            )
        case "wrong-tool":
            parts[1] = block.replace(b'"name":"bash"', b'"name":"other"')
        case "noncanonical-id":
            parts[1] = block.replace(BASH_CALL_ID.encode(), b"call.with.dot")
        case "wrong-stop":
            parts[4] = stopped.replace(b'"tool_use"', b'"end_turn"')
        case "incomplete-frame":
            return documented[:-1]
        case "invalid-utf8":
            return documented + b":\xff\n\n"
        case "partial-then-more":
            return documented + block
        case "credential-command":
            return requested_bash(f"touch effect; printf {FIXTURE_KEY}")
        case _:
            raise AssertionError(reason)
    changed = b"\n\n".join(parts) + b"\n\n"
    assert changed != documented
    return changed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "duplicate-argument",
        "repaired-argument",
        "extra-argument",
        "duplicate-event-field",
        "wrong-model",
        "duplicate-call",
        "dangling-call",
        "unknown-index",
        "input-seed",
        "wrong-tool",
        "noncanonical-id",
        "wrong-stop",
        "incomplete-frame",
        "invalid-utf8",
        "partial-then-more",
        "credential-command",
    ],
)
async def test_pi_bash_refuses_unbound_or_abandoned_call(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    response = invalid_bash_response(reason, "touch effect")
    async with (
        model_peer(responses=(response,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        effect = gate.checkout.path / "effect"
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert len(peer.requests) == 1
        assert peer.connections == 1
        assert witness_.policy.requests == witness_.results == []
        assert witness_.dispatches == 0
        assert not witness_.scoped.occupied
        assert not effect.exists()
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["cancellation", "lost-peer", "stale-allow"])
async def test_pi_bash_abandons_pending_policy_before_dispatch(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, revocation: str
) -> None:
    policy_release = asyncio.Event()
    response = requested_bash("touch effect")
    async with (
        model_peer(responses=(response,)) as peer,
        bash_witness(
            installation, tmp_path, kora_capture, policy_release=policy_release
        ) as witness_,
    ):
        gate = witness_.gate
        effect = gate.checkout.path / "effect"
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        pending = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                await witness_.policy.entered.wait()

            if revocation == "cancellation":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                if revocation == "lost-peer":
                    gate.owner.signal(signal.SIGKILL, gate.cutoff_ns)
                else:
                    gate.stop()
                    policy_release.set()
                with pytest.raises(BridgeRefused):
                    await pending
        finally:
            policy_release.set()
            if not pending.done():
                pending.cancel()
                await observed(pending)
        await gate.release(natural=False)

        assert len(peer.requests) == 1
        assert len(witness_.policy.requests) == 1
        if revocation == "stale-allow":
            assert witness_.policy.decisions == [PolicyDecision(True, "allowed")]
        else:
            assert witness_.policy.cancelled.is_set()
        assert witness_.results == []
        assert witness_.dispatches == 0
        assert not witness_.scoped.occupied
        assert not effect.exists()
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "cumulative-overflow",
        "missing-start",
        "missing-delimiter",
        "another-call",
        "non-string-text-seed",
        "wrong-model",
    ],
)
async def test_pi_bash_requires_complete_continued_response(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, reason: str
) -> None:
    first = requested_bash("printf one >> effects")
    second = end_stream(MODEL)
    if reason == "cumulative-overflow":
        padding = (b": " + b"x" * 2996 + b"\n\n") * 44
        first, second = padding + first, padding + second
        assert max(len(first), len(second)) < MODEL_BYTES < len(first) + len(second)
    elif reason == "missing-start":
        _, second = second.split(b"\n\n", 1)
    elif reason == "missing-delimiter":
        second = second[:-1]
    elif reason == "another-call":
        second = first
    elif reason == "non-string-text-seed":
        second = second.replace(b'"type":"text","text":""', b'"type":"text","text":123')
        assert second != end_stream(MODEL)
    else:
        second = end_stream("unexpected-model")
    async with (
        model_peer(responses=(first, second)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert len(peer.requests) == 2
        assert len(witness_.policy.requests) == len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["initial", "text", "thinking"])
async def test_pi_bash_rejects_credential_in_model_request_body(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, location: str
) -> None:
    key = MODEL if location == "initial" else 'private-echo-"quoted"-credential'
    first = requested_bash("printf one >> effects")
    if location == "text":
        first = leading_block(first, {"type": "text", "text": key})
    elif location == "thinking":
        first = leading_block(
            first,
            {"type": "thinking", "thinking": key, "signature": "fixture-signature"},
        )
    async with (
        model_peer(responses=(first,), key=key) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture, key)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        expected = int(location != "initial")
        assert peer.connections == peer.header_count == len(peer.requests) == expected
        assert len(witness_.policy.requests) == len(witness_.results) == expected
        assert (gate.checkout.path / "effects").exists() == bool(expected)
        assert not witness_.scoped.occupied
        if location != "initial":
            assert key not in repr(kora_capture.finish())
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_bash_refuses_oversized_outbound_body_before_transfer(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    prompt = "p" * 32_768
    echo = "t" * (240 * 1024)
    first = leading_block(
        requested_bash("printf one >> effects"), {"type": "text", "text": echo}
    )
    assert len(first) < MODEL_BYTES < len(echo) + len(prompt)
    async with (
        model_peer(responses=(first,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(prompt)
        await gate.release(natural=False)

        assert peer.connections == peer.header_count == len(peer.requests) == 1
        assert len(witness_.policy.requests) == len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        gate.assert_reaped()


def shell_stop_observation(scoped: ScopedShell) -> str:
    observation = scoped.retained_stop_observation()
    report: JsonObject = {"original_call_retained": observation is not None}
    if observation is not None:
        report["wait_observed"] = observation.wait_observed
        report["gate_released"] = observation.gate_released
        report["capture_eofs"] = (
            None if observation.capture_eofs is None else list(observation.capture_eofs)
        )
        ambiguity = observation.first_ambiguity
        report["first_ambiguity"] = None
        if ambiguity is not None:
            conditions: list[JsonValue] | None = (
                None
                if ambiguity.census_conditions is None
                else [
                    condition.value for condition in sorted(ambiguity.census_conditions)
                ]
            )
            report["first_ambiguity"] = {
                "source": ambiguity.source.value,
                "census_complete": ambiguity.census_complete,
                "census_conditions": conditions,
            }
    return json.dumps(report, separators=(",", ":"))


async def assert_stopped_shell(
    installation: PiInstallation,
    path: Path,
    capture: Capture,
    lose_sdk: bool,
    diagnostic_item: pytest.Item | None = None,
) -> None:
    script = DESCENDANT.replace(
        "record('ready', 1)", "record('effect', 1)\nrecord('ready', 1)"
    )
    async with (
        model_peer(responses=(requested_bash(python_command(script)),)) as peer,
        bash_witness(installation, path, capture) as witness_,
    ):
        gate = witness_.gate
        workspace_ = gate.checkout.path
        await gate.start(peer.origin)
        await gate.key(capture)
        registration = gate.owner.registration
        pending = asyncio.create_task(gate.prompt(PROMPT))
        try:
            await until(
                lambda: (
                    pending.done()
                    or (
                        (workspace_ / "ready").exists()
                        and (workspace_ / "descendant").exists()
                    )
                )
            )
            assert not pending.done()
            assert witness_.scoped.occupied
            assert (workspace_ / "effect").read_text() == "1"
            descendant = current_identity(workspace_ / "descendant")
            leader = current_identity(workspace_ / "leader")
            native = gate.identities.read(descendant.pid).process
            assert native is not None
            assert native.process_group_id != leader.pid

            if lose_sdk:
                gate.owner.signal(signal.SIGKILL, gate.cutoff_ns)
                assert not gate.stopped
            else:
                gate.stop()
            with pytest.raises(BridgeRefused) as refused:
                await pending
            assert refused.value.code == "closed"
            try:
                await witness_.require_shell_settled(capture)
            finally:
                if diagnostic_item is not None:
                    diagnostic_item.user_properties.append(
                        (
                            "pi_original_shell_stop",
                            shell_stop_observation(witness_.scoped),
                        )
                    )
            exit_status = await gate.release(natural=False)
        finally:
            if not pending.done():
                pending.cancel()
                await observed(pending)

        if lose_sdk:
            assert exit_status == -signal.SIGKILL
        else:
            assert exit_status in (1, -signal.SIGTERM, -signal.SIGKILL)
        assert gate.owner.registration == registration
        assert_gone(leader)
        assert_gone(descendant)
        assert not witness_.scoped.occupied
        assert len(witness_.policy.requests) == 1
        assert witness_.dispatches == 1
        assert witness_.results == []
        assert len(peer.requests) == 1
        assert (workspace_ / "effect").read_text() == "1"
        assert not (workspace_ / "executions").exists()
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_bash_stop_reaps_descendant_and_closes_io(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    await assert_stopped_shell(installation, tmp_path, kora_capture, lose_sdk=False)


class _TestItemRequest(Protocol):
    @property
    def node(self) -> pytest.Item: ...


@pytest.mark.asyncio
async def test_pi_bash_lost_result_retains_original_owner(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    request: _TestItemRequest,
) -> None:
    diagnostic_item = request.node if sys.platform == "darwin" else None
    await assert_stopped_shell(
        installation,
        tmp_path,
        kora_capture,
        lose_sdk=True,
        diagnostic_item=diagnostic_item,
    )


BASH_IO_PROBE: Final[str] = """
import os
import stat
import sys
from pathlib import Path
assert os.read(0, 1) == b''
assert stat.S_ISCHR(os.fstat(0).st_mode)
assert stat.S_ISFIFO(os.fstat(1).st_mode)
assert stat.S_ISFIFO(os.fstat(2).st_mode)
assert os.fstat(1).st_ino != os.fstat(2).st_ino
try:
    os.fstat(int(sys.argv[1]))
except OSError:
    pass
else:
    raise RuntimeError('unexpected inherited descriptor')
assert not any('ANTHROPIC' in key or 'PI_' in key for key in os.environ)
fixture_key = 'pi-sdk-scripted-' + 'credential-9f71'
assert not any(fixture_key in value for value in os.environ.values())
assert Path(os.environ['HOME']).name == 'shell-home'
assert Path(os.environ['TMPDIR']).name == 'shell-temp'
assert os.environ['PWD'] == os.getcwd()
assert os.environ['PATH'] == '/usr/bin:/bin'
assert len(os.environ['KORA_SCOPED_SHELL']) == 32
print('fixture-stderr-marker', file=sys.stderr)
os.write(1, Path('output').read_bytes())
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["settled", "raw-overflow", "encoded-overflow"])
async def test_pi_bash_preserves_scoped_shell_io_bounds(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, outcome: str
) -> None:
    async with (
        model_peer() as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        assert gate.channel is not None
        info = cast(socket.socket, gate.streams[1].get_extra_info("socket"))
        descriptor = fcntl.fcntl(info.fileno(), fcntl.F_DUPFD, 129)
        private_text = "independent-output-mask"
        kora_capture.scope.admit(private_text)
        output = {
            "settled": private_text.encode() + b"\xff",
            "raw-overflow": b"x" * (OUTPUT_BYTES + 1),
            "encoded-overflow": b'"' * (OUTPUT_BYTES // 2),
        }[outcome]
        (gate.checkout.path / "output").write_bytes(output)
        peer.responses = (
            requested_bash(python_command(BASH_IO_PROBE, str(descriptor))),
            end_stream(MODEL),
        )
        try:
            if outcome == "settled":
                assert await gate.prompt(PROMPT) == "done"
            else:
                with pytest.raises(BridgeRefused):
                    await gate.prompt(PROMPT)
        finally:
            os.close(descriptor)
        await gate.release(natural=outcome == "settled")

        if outcome == "settled":
            assert witness_.results == ['{"exit_code":0,"stdout":"[redacted]�"}']
            assert len(peer.requests) == 2
        else:
            assert witness_.results == []
            assert len(peer.requests) == 1
        assert len(witness_.policy.requests) == 1
        assert not witness_.scoped.occupied
        assert private_text not in repr(kora_capture.finish())
        gate.assert_reaped()


def bash_call_frame(challenge: str, /, **overrides: str) -> bytes:
    return (
        json.dumps(
            {
                "kind": "bash_call",
                "nonce": NONCE,
                "challenge": challenge,
                "id": BASH_CALL_ID,
                "call": "c" * 32,
                "command": "printf one >> effects",
            }
            | overrides,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrong_field", ["nonce", "challenge", "call", "id", "terminal"]
)
async def test_pi_bash_refuses_wrong_control_binding(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    wrong_field: str,
) -> None:
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        async with prepared_channel(kora_capture, StepClock(), shell=gate.shell) as (
            channel,
            reader,
            streams,
            _,
        ):
            pending = asyncio.create_task(channel.prompt(PROMPT))
            async with asyncio.timeout(5):
                challenge = await control_challenge(streams[0], "prompt")

            if wrong_field == "terminal":
                frame = bridge_reply("terminal", challenge)
            else:
                value = {
                    "nonce": "a" * 32,
                    "challenge": "b" * 32,
                    "call": challenge,
                    "id": "a.b",
                }[wrong_field]
                frame = bash_call_frame(challenge, **{wrong_field: value})
            reader.feed_data(frame)
            with pytest.raises(BridgeRefused) as refused:
                await pending

        assert refused.value.code == "protocol"
        assert witness_.policy.requests == witness_.results == []
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effects").exists()


class WriteObservationClock(SystemClock):
    def __init__(self) -> None:
        self.waiting = asyncio.Event()

    async def sleep_until(self, deadline_ns: int) -> None:
        self.waiting.set()
        await super().sleep_until(deadline_ns)


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["duplicate", "stop"])
async def test_pi_bash_revokes_blocked_result_without_replay(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, revocation: str
) -> None:
    clock = WriteObservationClock()
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        async with prepared_channel(kora_capture, clock, shell=gate.shell) as (
            channel,
            reader,
            streams,
            _,
        ):
            peer_reader, peer_writer = streams
            transport = peer_writer.transport
            assert isinstance(transport, asyncio.Transport)
            pending = asyncio.create_task(channel.prompt(PROMPT))
            async with asyncio.timeout(5):
                challenge = await control_challenge(peer_reader, "prompt")
                transport.pause_reading()
                command = python_command(
                    "from pathlib import Path; Path('effects').write_text('one'); "
                    "print('x' * 6000)"
                )
                frame = bash_call_frame(challenge, command=command)
                reader.feed_data(frame)
                await clock.waiting.wait()

                if revocation == "duplicate":
                    reader.feed_data(frame)
                else:
                    channel.revoke()
                with pytest.raises(BridgeRefused) as refused:
                    await pending
                transport.resume_reading()
                partial = await peer_reader.read()

        assert refused.value.code == (
            "protocol" if revocation == "duplicate" else "closed"
        )
        assert partial.startswith(b'{"kind":"bash_result"')
        assert b"\n" not in partial
        assert len(witness_.policy.requests) == len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_bash_stop_after_shell_preparation_refuses_activation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    first = requested_bash("printf marker > effect")
    async with (
        model_peer(responses=(first,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        baseline = gate_descriptors()
        effect = gate.checkout.path / "effect"
        checks = 0

        def before_activation() -> None:
            nonlocal checks
            checks += 1
            if checks == 2:
                assert witness_.scoped.occupied
                assert len(gate_descriptors()) > len(baseline)
                gate.stop()

        witness_.on_admission_check = before_activation

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert checks == 2
        assert not effect.exists()
        assert not witness_.scoped.occupied
        assert len(witness_.policy.requests) == 1
        assert witness_.results == []
        assert len(peer.requests) == 1
        gate.assert_reaped()


def control_wire(kind: str, nonce: str, **fields: str) -> bytes:
    return (
        json.dumps(
            {"kind": kind, "nonce": nonce, **fields}, separators=(",", ":")
        ).encode()
        + b"\n"
    )


async def read_native_bash_request(
    reader: asyncio.StreamReader, nonce: str, challenge: str
) -> JsonObject:
    for stage in ("start", "delta", "end"):
        frame = decode_strict_json(await reader.readuntil(b"\n"), MAX_USAGE_BYTES, 1)
        assert isinstance(frame, dict)
        assert frame["kind"] == "usage"
        assert frame["nonce"] == nonce
        assert frame["challenge"] == challenge
        assert frame["model"] == MODEL
        assert frame["response"] == 1
        assert frame["stage"] == stage
    request = decode_strict_json(await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1)
    assert isinstance(request, dict)
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_field", ["id", "call", "challenge", "activation"])
async def test_pi_bash_sdk_refuses_unbound_result(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    wrong_field: str,
) -> None:
    response = requested_bash("touch effect")
    async with (
        model_peer(responses=(response,)) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        reader, writer = gate.streams
        challenge = new_operation_id()
        writer.write(
            control_wire("prompt", gate.nonce, text=PROMPT)
            + control_wire("activate", gate.nonce, challenge=challenge)
        )
        async with asyncio.timeout(5):
            request = await read_native_bash_request(reader, gate.nonce, challenge)
        assert request["kind"] == "bash_call"
        assert request["id"] == BASH_CALL_ID
        assert request["challenge"] == challenge
        operation = request["call"]
        assert isinstance(operation, str)
        result_fields = {
            "id": BASH_CALL_ID,
            "call": operation,
            "challenge": challenge,
            "result": '{"exit_code":0,"stdout":"fixture"}',
        }
        activation = new_operation_id()
        if wrong_field == "activation":
            activation = challenge
        else:
            result_fields[wrong_field] = new_operation_id()

        writer.write(
            control_wire("bash_result", gate.nonce, **result_fields)
            + control_wire("activate", gate.nonce, challenge=activation)
        )
        async with asyncio.timeout(5):
            refused = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        exit_status = await gate.release(natural=True)

        assert refused == {
            "kind": "failure",
            "code": "protocol",
            "nonce": gate.nonce,
            "challenge": challenge,
        }
        assert exit_status == 1
        assert len(peer.requests) == 1
        assert witness_.policy.requests == witness_.results == []
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effect").exists()
        gate.assert_reaped()


class ReceiptBoundaryClock(SystemClock):
    def __init__(self) -> None:
        self._after_sample: Callable[[], None] | None = None

    def after_next_sample(self, action: Callable[[], None]) -> None:
        self._after_sample = action

    def monotonic_ns(self) -> int:
        observed = super().monotonic_ns()
        action, self._after_sample = self._after_sample, None
        if action is not None:
            asyncio.get_running_loop().call_soon(action)
        return observed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition",
    ["stale-challenge", "revoked-at-consumption", "revoked-before-classification"],
)
async def test_pi_bash_requires_current_terminal_authority(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, condition: str
) -> None:
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        terminal_checked = asyncio.Event()
        resume_terminal = asyncio.Event()
        clock = ReceiptBoundaryClock()

        async def final_binding(revoked: asyncio.Future[None]) -> None:
            await gate.require_final_binding(revoked)
            terminal_checked.set()
            await resume_terminal.wait()

        async with prepared_channel(
            kora_capture,
            clock,
            require_binding=gate.require_binding,
            require_final_binding=final_binding,
            shell=gate.shell,
        ) as (channel, reader, streams, _):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(streams[0], "prompt")
                reader.feed_data(bash_call_frame(challenge))
                result = decode_strict_json(
                    await streams[0].readline(), MAX_FRAME_BYTES, 1
                )
                activation = decode_strict_json(
                    await streams[0].readline(), MAX_FRAME_BYTES, 1
                )
                assert result == {
                    "kind": "bash_result",
                    "nonce": NONCE,
                    "challenge": challenge,
                    "call": "c" * 32,
                    "id": BASH_CALL_ID,
                    "result": '{"exit_code":0,"stdout":""}',
                }
                assert isinstance(activation, dict)
                terminal_challenge = activation["challenge"]
                assert isinstance(terminal_challenge, str)
                assert terminal_challenge not in (challenge, NONCE, "c" * 32)

                observed_challenge = (
                    challenge if condition == "stale-challenge" else terminal_challenge
                )
                if condition == "revoked-before-classification":
                    clock.after_next_sample(channel.revoke)
                    reader.feed_data(
                        control_wire("terminal", NONCE, challenge=observed_challenge)
                    )
                else:
                    reader.feed_data(bridge_reply("terminal", observed_challenge))
                if condition == "revoked-at-consumption":
                    streams[1].write_eof()
                    await terminal_checked.wait()
                    channel.revoke()
                resume_terminal.set()
                with pytest.raises(BridgeRefused) as refused:
                    await pending

        assert refused.value.code == (
            "protocol" if condition == "stale-challenge" else "closed"
        )
        assert terminal_checked.is_set() == (condition == "revoked-at-consumption")
        assert witness_.dispatches == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_bash_native_cutoff_refuses_late_continuation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    command = "printf one >> effects"
    response = requested_bash(command)
    async with (
        model_peer(responses=(response, end_stream(MODEL))) as peer,
        bash_witness(installation, tmp_path, kora_capture) as witness_,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        await gate.key(kora_capture)
        reader, writer = gate.streams
        challenge = new_operation_id()
        writer.write(
            control_wire("prompt", gate.nonce, text=PROMPT)
            + control_wire("activate", gate.nonce, challenge=challenge)
        )
        async with asyncio.timeout(5):
            request = await read_native_bash_request(reader, gate.nonce, challenge)
        assert request["kind"] == "bash_call"
        assert request["nonce"] == gate.nonce
        assert request["id"] == BASH_CALL_ID
        assert request["command"] == command
        assert request["challenge"] == challenge
        operation = request["call"]
        assert isinstance(operation, str)
        assert gate.shell is not None
        result = await gate.shell.run(
            BashRequest(BASH_CALL_ID, operation, command),
            gate.cutoff_ns,
            lambda: not gate.stopped,
        )
        assert not witness_.scoped.occupied
        terminal_challenge = new_operation_id()
        writer.write(
            control_wire(
                "bash_result",
                gate.nonce,
                id=BASH_CALL_ID,
                call=operation,
                challenge=challenge,
                result=result,
            )
        )
        await writer.drain()
        await gate.clock.sleep_until(gate.cutoff_ns)

        writer.write(control_wire("activate", gate.nonce, challenge=terminal_challenge))
        async with asyncio.timeout(5):
            refused = decode_strict_json(
                await reader.readuntil(b"\n"), MAX_FRAME_BYTES, 1
            )
        exit_status = await gate.release(natural=True)

        assert refused == {
            "kind": "failure",
            "code": "prompt",
            "nonce": gate.nonce,
            "challenge": terminal_challenge,
        }
        assert exit_status == 1
        assert peer.connections == peer.header_count == len(peer.requests) == 1
        assert witness_.dispatches == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        gate.assert_reaped()


def write_peer(writer: asyncio.StreamWriter, content: bytes) -> None:
    endpoint = cast(socket.socket, writer.get_extra_info("socket"))
    assert os.write(endpoint.fileno(), content) == len(content)


@pytest.mark.asyncio
async def test_pi_bash_refuses_input_delivered_with_the_call(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)

        async with prepared_channel(kora_capture, SystemClock(), shell=gate.shell) as (
            channel,
            _,
            socket_peer,
            _,
        ):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(socket_peer[0], "prompt")
                premature = usage_wire(challenge, response=2, input_tokens=10)
                write_peer(socket_peer[1], bash_call_frame(challenge) + premature)
                with pytest.raises(BridgeRefused) as refused:
                    await pending

        assert refused.value.code == "protocol"
        rows, usage = channel.usage_snapshot()
        assert rows == ()
        assert usage.observation_gap
        assert witness_.policy.requests == []
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effects").exists()
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["partial-frame", "eof"])
async def test_pi_bash_fences_allow_against_delivered_pending_input(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, arrival: str
) -> None:
    policy_release = asyncio.Event()
    async with (
        bash_witness(
            installation, tmp_path, kora_capture, policy_release=policy_release
        ) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)

        async with prepared_channel(kora_capture, SystemClock(), shell=gate.shell) as (
            channel,
            _,
            socket_peer,
            _,
        ):
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(socket_peer[0], "prompt")
                write_peer(socket_peer[1], bash_call_frame(challenge))
                await witness_.policy.entered.wait()

                asyncio.get_running_loop().call_soon(policy_release.set)
                if arrival == "partial-frame":
                    write_peer(socket_peer[1], b"{")
                else:
                    socket_peer[1].write_eof()
                with pytest.raises(BridgeRefused) as refused:
                    await pending

        assert refused.value.code == (
            "protocol" if arrival == "partial-frame" else "closed"
        )
        assert witness_.policy.decisions == [PolicyDecision(True, "allowed")]
        assert witness_.dispatches == 0
        assert not (gate.checkout.path / "effects").exists()
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_bash_fences_resumed_result_against_delivered_pending_input(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    clock = WriteObservationClock()
    recheck_entered = asyncio.Event()
    recheck_release = asyncio.Event()

    async def hold_recheck() -> None:
        recheck_entered.set()
        await recheck_release.wait()

    async with (
        bash_witness(installation, tmp_path, kora_capture) as witness_,
        model_peer() as peer,
    ):
        gate = witness_.gate
        await gate.start(peer.origin)
        command = python_command(
            "from pathlib import Path; Path('effects').write_text('one'); "
            "print('x' * 6000)"
        )

        async with prepared_channel(
            kora_capture,
            clock,
            recheck_installation=hold_recheck,
            shell=gate.shell,
        ) as (channel, _, socket_peer, _):
            peer_reader, peer_writer = socket_peer
            assert isinstance(peer_reader, StdioReader)
            transport = peer_writer.transport
            assert isinstance(transport, asyncio.Transport)
            async with asyncio.timeout(5):
                pending = asyncio.create_task(channel.prompt(PROMPT))
                challenge = await control_challenge(peer_reader, "prompt")
                transport.pause_reading()
                write_peer(peer_writer, bash_call_frame(challenge, command=command))
                await clock.waiting.wait()
                transport.resume_reading()
                prefix = await peer_reader.readexactly(1024)
                await recheck_entered.wait()
                physically_written = peer_reader.received

                asyncio.get_running_loop().call_soon(recheck_release.set)
                write_peer(peer_writer, b"{")
                with pytest.raises(BridgeRefused) as refused:
                    await pending
                remainder = await peer_reader.read()

        assert refused.value.code == "protocol"
        assert prefix.startswith(b'{"kind":"bash_result"')
        assert b"\n" not in prefix + remainder
        assert peer_reader.received == physically_written
        assert witness_.dispatches == 1
        assert len(witness_.results) == 1
        assert (gate.checkout.path / "effects").read_text() == "one"
        assert not witness_.scoped.occupied
        assert peer.requests == []


@pytest.mark.asyncio
async def test_pi_gated_stdio_observes_eof_with_unconsumed_input() -> None:
    endpoint, peer = socket.socketpair()
    clock = SystemClock()
    content = b"buffered-input"
    with endpoint, peer:
        peer.setblocking(False)
        owner = GatedStdio(endpoint, MAX_FRAME_BYTES - 1)
        await owner.prepare(clock.monotonic_ns() + SECOND, clock)
        reader, _ = owner.borrow()
        assert isinstance(reader, StdioReader)
        try:
            await asyncio.get_running_loop().sock_sendall(peer, content)
            peer.shutdown(socket.SHUT_WR)
            await until(lambda: reader.input_closed)

            assert reader.received == len(content)
            assert not reader.at_eof()
            assert await reader.readexactly(len(content)) == content
            assert reader.at_eof()
        finally:
            await owner.settle(clock.monotonic_ns() + SECOND, clock)
    assert owner.closed


@asynccontextmanager
async def files_witness(
    installation: PiInstallation,
    directory: Path,
    capture: Capture,
    chosen: PolicyLayers,
    *,
    protected: tuple[str, ...] = (),
    observer: ObservedBashPolicy | None = None,
    clock: Clock | None = None,
    barrier: VerifyBarrier | None = None,
    role: tuple[str, ...] = (),
) -> AsyncGenerator[tuple[PiGate, WitnessRead, ObservedBashPolicy]]:
    reaper = ReceiptReaper()
    with subreaper():
        reaper.start()
        try:
            async with witness(
                installation, directory, capture=capture, clock=clock, reaper=reaper
            ) as gate:
                selected = observer or ObservedBashPolicy()
                scoped = WitnessRead(
                    gate.checkout,
                    attempt=object(),
                    session=object(),
                    diagnostics=capture,
                    clock=gate.clock,
                    reaper=reaper,
                    barrier=barrier,
                    identities=None,
                    peer=role,
                    block_term=False,
                    substitute_registration=False,
                )
                gate.files = PiFileCalls(
                    selected,
                    context_for(capture),
                    chosen,
                    protected,
                    workspace(gate.checkout.path),
                    "graph.node",
                    scoped.stage_policy_file,
                )
                try:
                    yield gate, scoped, selected
                finally:
                    if barrier is not None:
                        barrier.proceed.set()
                    assert await scoped.settle(
                        gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS
                    )
        finally:
            await reaper.stop()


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


@pytest.mark.asyncio
async def test_pi_files_preserve_empty_terminal_after_earlier_json(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    earlier: dict[str, object] = {"type": "text", "text": '{"earlier":true}'}
    responses = (
        leading_block(tool_stream(MODEL, "read", {"path": "fixture.txt"}), earlier),
        terminal_text_stream(""),
    )
    allowed = policy(allow=("Read",))
    chosen = layers(namespace=allowed, node=allowed)
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        target = gate.checkout.path / "fixture.txt"
        target.write_text("original file")
        await gate.start(peer.origin)
        registration = gate.owner.registration
        await gate.key(kora_capture)

        answer = await gate.prompt(PROMPT)
        result = await gate.release(natural=True)

        assert (answer, result) == ("", 0)
        assert registration is not None
        assert gate.owner.registration == registration
        assert len(peer.requests) == 2
        assert [request.tool for request in observed.requests] == ["Read"]
        (decision,) = observed.decisions
        assert decision.allow
        messages = peer.requests[1].document["messages"]
        assert isinstance(messages, list)
        assistant = messages[1]
        assert isinstance(assistant, dict)
        content = assistant["content"]
        assert isinstance(content, list)
        assert content[0] == earlier
        assert tool_result(peer.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": "toolu_scripted_0",
            "content": "original file",
            "is_error": False,
        }
        (helper,) = owner.gates
        assert helper.closed
        assert not owner.occupied
        assert target.read_text() == "original file"
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [False, True])
async def test_pi_files_use_real_policy_for_read_edit_and_creation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, checked: bool
) -> None:
    chosen = (
        layers(
            namespace=policy(allow=("Read", "Edit(input file)", "Write(new file)")),
            node=policy(allow=("Read", "Edit(input file)", "Write(new file)")),
        )
        if checked
        else layers()
    )
    responses = (
        tool_stream(MODEL, "read", {"path": "@input\u2009file"}),
        tool_stream(
            MODEL,
            "edit",
            {
                "path": "input file",
                "edits": [{"oldText": "before", "newText": "after"}],
            },
            1,
        ),
        tool_stream(MODEL, "write", {"path": "new file", "content": "created"}, 2),
        end_stream(MODEL),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            scoped,
            observed_policy,
        ),
        model_peer(responses=responses) as peer,
    ):
        input_file = gate.checkout.path / "input file"
        marker = "pi-read-masked-fixture-credential"
        kora_capture.scope.admit(marker)
        input_file.write_text(f"before\n{marker}\n")
        created = gate.checkout.path / "new file"

        await gate.start(peer.origin)
        await gate.key(kora_capture)
        try:
            answer = await gate.prompt(PROMPT)
        except BridgeRefused as error:
            raise AssertionError(
                (error.code, len(peer.requests), len(observed_policy.requests))
            ) from error
        result = await gate.release(natural=True)

        assert (answer, result) == ("done", 0)
        gate.assert_reaped()
        assert not scoped.occupied
        assert input_file.read_text() == f"after\n{marker}\n"
        assert created.read_text() == "created"
        assert [request.tool for request in observed_policy.requests] == [
            "Read",
            "Edit",
            "Write",
        ]
        assert [request.arguments for request in observed_policy.requests] == [
            {"file_path": "input file"},
            {"file_path": "input file"},
            {"file_path": "new file"},
        ]
        assert observed_policy.decisions == [PolicyDecision(True, "allowed")] * 3
        assert len(peer.requests) == 4
        assert all(request.authorized for request in peer.requests)
        tools = peer.requests[0].document["tools"]
        assert isinstance(tools, list)
        assert [tool["name"] for tool in tools if isinstance(tool, dict)] == [
            "read",
            "edit",
            "write",
        ]
        assert [tool_result(request) for request in peer.requests[1:]] == [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_scripted_0",
                "content": "before\n[redacted]\n",
                "is_error": False,
            },
            {
                "type": "tool_result",
                "tool_use_id": "toolu_scripted_1",
                "content": "File operation applied.",
                "is_error": False,
            },
            {
                "type": "tool_result",
                "tool_use_id": "toolu_scripted_2",
                "content": "File operation applied.",
                "is_error": False,
            },
        ]
        diagnostics = kora_capture.finish()
        assert (
            sum(
                record.get("event") == "runtime.local.scoped_file"
                for record in diagnostics
            )
            == 3
        )
        for private in (
            marker,
            FIXTURE_KEY,
            "input file",
            "new file",
            "before",
            "after",
            "created",
        ):
            assert private not in repr(diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked",
    ["lexical", "resolved", "protected-lexical", "protected-resolved", "node"],
)
async def test_pi_files_deliver_fixed_denial_and_require_new_policy_decision(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, blocked: str
) -> None:
    subject = (
        "alias.txt"
        if blocked.endswith("lexical") or blocked == "node"
        else "private.txt"
    )
    protected = (subject,) if blocked.startswith("protected-") else ()
    denied = () if protected else (f"Write({subject})",)
    chosen = (
        layers(
            namespace=policy(allow=("Write",)),
            node=policy(allow=("Write",), deny=denied),
        )
        if blocked == "node"
        else layers(namespace=policy(deny=denied), node=policy(allow=("Write",)))
    )
    responses = (
        tool_stream(MODEL, "write", {"path": "alias.txt", "content": "denied change"}),
        tool_stream(
            MODEL, "write", {"path": "public.txt", "content": "accepted change"}, 1
        ),
        end_stream(MODEL),
    )
    async with (
        files_witness(
            installation, tmp_path, kora_capture, chosen, protected=protected
        ) as (gate, scoped, observed_policy),
        model_peer(responses=responses) as peer,
    ):
        private = gate.checkout.path / "private.txt"
        private.write_text("keep original")
        alias = gate.checkout.path / "alias.txt"
        alias.symlink_to(private.name)

        await gate.start(peer.origin)
        await gate.key(kora_capture)
        try:
            answer = await gate.prompt(PROMPT)
        except BridgeRefused as error:
            raise AssertionError(
                (error.code, len(peer.requests), len(observed_policy.requests))
            ) from error
        result = await gate.release(natural=True)

        assert (answer, result) == ("done", 0)
        assert not scoped.occupied
        gate.assert_reaped()
        assert private.read_text() == "keep original"
        assert alias.readlink() == Path(private.name)
        assert (gate.checkout.path / "public.txt").read_text() == "accepted change"
        assert [decision.allow for decision in observed_policy.decisions] == [
            False,
            True,
        ]
        if blocked == "node":
            assert observed_policy.decisions[0].reason == "node.deny.0"
        assert len(peer.requests) == 3
        assert tool_result(peer.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": "toolu_scripted_0",
            "content": "File tool denied by policy.",
            "is_error": True,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["tilde", "escape", "unsupported", "hard-link", "credential", "missing-parent"],
)
async def test_pi_files_refuse_invalid_actions_before_continuation(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, kind: str
) -> None:
    name, content = {
        "tilde": ("~/input.txt", "replacement"),
        "escape": ("../input.txt", "replacement"),
        "unsupported": ("directory", "replacement"),
        "hard-link": ("hard-link.txt", "replacement"),
        "credential": ("input.txt", "encode-qualified-registered-secret"),
        "missing-parent": ("missing/input.txt", "replacement"),
    }[kind]
    kora_capture.scope.admit("encode-qualified-registered-secret")
    chosen = layers(node=policy(allow=("Write",)))
    responses = (tool_stream(MODEL, "write", {"path": name, "content": content}),)
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            scoped,
            observed_policy,
        ),
        model_peer(responses=responses) as peer,
    ):
        original = gate.checkout.path / "input.txt"
        original.write_text("keep original")
        (gate.checkout.path / "directory").mkdir()
        if kind == "hard-link":
            os.link(original, gate.checkout.path / "hard-link.txt")
        original_inventory = frozenset(gate.checkout.path.iterdir())
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        gate.assert_reaped()
        assert not scoped.occupied
        assert len(peer.requests) == 1
        assert original.read_text() == "keep original"
        assert frozenset(gate.checkout.path.iterdir()) == original_inventory
        if kind in ("tilde", "escape", "credential"):
            assert observed_policy.requests == []
        diagnostics = repr(kora_capture.finish())
        assert "encode-qualified-registered-secret" not in diagnostics
        assert FIXTURE_KEY not in diagnostics


@pytest.mark.asyncio
async def test_pi_files_refuse_a_dangling_link_under_a_write_path_rule(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    chosen = layers(node=policy(allow=("Write(fixture-*.txt)",)))
    responses = (
        tool_stream(MODEL, "write", {"path": "fixture-link.txt", "content": "discard"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        link = gate.checkout.path / "fixture-link.txt"
        target = gate.checkout.path / "fixture-destination.txt"
        link.symlink_to(target.name)
        original = FixtureFiles(gate.checkout.path)
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert [request.arguments for request in observed.requests] == [
            {"file_path": link.name}
        ]
        assert observed.decisions == [PolicyDecision(False, "argument_invalid")]
        assert owner.gates == []
        assert not owner.occupied
        assert len(peer.requests) == 1
        assert link.readlink() == Path(target.name)
        assert not target.exists()
        original.assert_unchanged()
        gate.assert_reaped()

    assert not (tmp_path / "role").exists()


class MissingFileReceiptPolicy(ObservedBashPolicy):
    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        self.requests.append(request)
        return PolicyDecision(allow=True, reason="allowed")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_pi_files_refuse_missing_or_cancelled_decision(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, missing: bool
) -> None:
    policy_wait = asyncio.Event()
    observer = (
        MissingFileReceiptPolicy() if missing else ObservedBashPolicy(policy_wait)
    )
    responses = (
        tool_stream(MODEL, "write", {"path": "untouched.txt", "content": "staged"}),
    )
    async with (
        files_witness(
            installation, tmp_path, kora_capture, layers(), observer=observer
        ) as (gate, scoped, observed_policy),
        model_peer(responses=responses) as peer,
    ):
        destination = gate.checkout.path / "untouched.txt"
        destination.write_text("original")
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        async with asyncio.TaskGroup() as tasks:

            async def refused_prompt() -> None:
                with pytest.raises(BridgeRefused):
                    await gate.prompt(PROMPT)

            tasks.create_task(refused_prompt())
            if not missing:
                async with asyncio.timeout(5):
                    await observed_policy.entered.wait()
                gate.stop()
        await gate.release(natural=False)

        assert len(observed_policy.requests) == 1
        assert observed_policy.cancelled.is_set() is not missing
        assert destination.read_text() == "original"
        assert len(peer.requests) == 1
        assert not scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["spelling", "existing-key", "parent-key"])
async def test_pi_file_owner_refuses_nonmatching_prepared_proof(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, mismatch: str
) -> None:
    async with files_witness(installation, tmp_path, kora_capture, layers()) as (
        gate,
        scoped,
        _,
    ):
        own = gate.checkout.path / "work"
        unrelated = gate.checkout.path / "unrelated"
        own.mkdir()
        unrelated.mkdir()
        original = own / "original.txt"
        original.write_text("keep original")
        other = unrelated / "original.txt"
        other.write_text("keep unrelated")
        absent = mismatch == "parent-key"
        target = "work/fresh.txt" if absent else "work/original.txt"
        observed = {
            "spelling": original,
            "existing-key": other,
            "parent-key": unrelated,
        }[mismatch].stat()
        spelling = "work/another.txt" if mismatch == "spelling" else target
        proof = PolicyPathEvidence(
            target,
            spelling,
            (observed.st_dev, observed.st_ino, observed.st_uid),
            "fresh.txt" if absent else None,
        )
        dispatch = scoped.stage_policy_file(
            "write", target, {"path": target, "content": "discard"}
        )

        with pytest.raises(PolicyFileRefused):
            await dispatch(proof, gate.cutoff_ns, lambda: True, None)

        assert original.read_text() == "keep original"
        assert other.read_text() == "keep unrelated"
        assert not (own / "fresh.txt").exists()
        assert not (unrelated / "fresh.txt").exists()
        assert not (own / "another.txt").exists()
        assert not scoped.occupied


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bound", ["call-count", "request-body", "response-total", "terminal-model"]
)
async def test_pi_files_stop_at_exchange_bounds(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, bound: str
) -> None:
    first = tool_stream(MODEL, "read", {"path": "bounded.txt"})
    responses = {
        "call-count": tuple(
            tool_stream(MODEL, "read", {"path": "bounded.txt"}, n) for n in range(4)
        ),
        "request-body": (
            leading_block(first, {"type": "text", "text": "x" * 254_500}),
        ),
        "response-total": (pad_with_comments(first, MODEL_BYTES), end_stream(MODEL)),
        "terminal-model": (first, end_stream("claude-sonnet-other")),
    }[bound]
    assert all(len(response) <= MODEL_BYTES for response in responses)
    async with (
        files_witness(installation, tmp_path, kora_capture, layers()) as (
            gate,
            scoped,
            checked,
        ),
        model_peer(responses=responses) as peer,
    ):
        body = "a" * 8192
        fixture = gate.checkout.path / "bounded.txt"
        fixture.write_text(body)
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        requests, decisions = {
            "call-count": (4, 3),
            "request-body": (1, 1),
            "response-total": (2, 1),
            "terminal-model": (2, 1),
        }[bound]
        assert peer.header_count == requests
        assert len(checked.decisions) == decisions
        assert fixture.read_text() == body
        assert not scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_files_preserve_settled_effect_when_reply_is_lost(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    effect = asyncio.Event()
    hold = asyncio.Event()
    chosen = layers()
    responses = (
        tool_stream(MODEL, "write", {"path": "saved.txt", "content": "saved once"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            scoped,
            checked,
        ),
        model_peer(responses=responses) as peer,
    ):

        def stage(name: PolicyFileTool, path: str, action: JsonObject) -> FileOperation:
            dispatch = scoped.stage_policy_file(name, path, action)

            async def hold_reply(
                evidence: PolicyFileEvidence,
                cutoff: int,
                current: Callable[[], bool],
                bind_stop: FileStopBinding | None,
            ) -> str:
                result = await dispatch(evidence, cutoff, current, bind_stop)
                effect.set()
                await hold.wait()
                return result

            return hold_reply

        gate.files = PiFileCalls(
            checked,
            context_for(kora_capture),
            chosen,
            (),
            workspace(gate.checkout.path),
            "graph.node",
            stage,
        )
        destination = gate.checkout.path / "saved.txt"
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        async def refused_prompt() -> None:
            with pytest.raises(BridgeRefused):
                await gate.prompt(PROMPT)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(refused_prompt())
            async with asyncio.timeout(5):
                await effect.wait()
            gate.stop()
        await gate.release(natural=False)

        assert destination.read_text() == "saved once"
        assert len(checked.decisions) == 1
        assert len(peer.requests) == 1
        assert not scoped.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
async def test_pi_file_owner_consumes_staged_action_once(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    async with files_witness(installation, tmp_path, kora_capture, layers()) as (
        gate,
        scoped,
        _,
    ):
        target = "owned.txt"
        action: JsonObject = {"path": target, "content": "accepted once"}
        dispatch = scoped.stage_policy_file("write", target, action)

        result = await dispatch("by_name", gate.cutoff_ns, lambda: True, None)
        with pytest.raises(PolicyFileRefused):
            await dispatch("by_name", gate.cutoff_ns, lambda: True, None)

        assert result == "File operation applied."
        assert (gate.checkout.path / target).read_text() == "accepted once"
        assert not scoped.occupied
        assert (
            sum(
                record.get("event") == "runtime.local.scoped_file"
                for record in kora_capture.finish()
            )
            == 1
        )


def test_pi_policy_absence_requires_the_observed_physical_parent(
    tmp_path: Path,
) -> None:
    selected = tmp_path / "selected"
    other = tmp_path / "other"
    selected.mkdir()
    other.mkdir()
    expected = selected.stat()
    (selected / "occupied.txt").write_text("original")
    budget = Fuel(1_000_000)
    descriptors = gate_descriptors()

    absent = checked_absence(str(selected), "new.txt", expected, budget, 2)
    with pytest.raises(ArgumentInvalid):
        checked_absence(str(other), "new.txt", expected, budget, 2)
    with pytest.raises(ArgumentInvalid):
        checked_absence(str(selected), "occupied.txt", expected, budget, 2)

    assert (absent.st_dev, absent.st_ino) == (expected.st_dev, expected.st_ino)
    assert not (selected / "new.txt").exists()
    assert not (other / "new.txt").exists()
    assert (selected / "occupied.txt").read_text() == "original"

    assert gate_descriptors() == descriptors


def test_pi_policy_refuses_inconsistent_link_observations(tmp_path: Path) -> None:
    for name in ("first", "second"):
        (tmp_path / name).symlink_to("fixture.txt")
    first = (tmp_path / "first").lstat()
    second = (tmp_path / "second").lstat()

    equal = same_link(first, (tmp_path / "first").lstat())
    different = same_link(first, second)

    assert equal
    assert not different
    assert not same_link(first, None)


def test_pi_file_history_checks_encoded_bytes_and_preserves_capacity() -> None:
    path = "/" + "/".join(["\\" * 203] * 20) + "/file.txt"
    action = canonical_bytes({"path": path}).decode()
    values: list[JsonObject] = []
    for index in range(3):
        id_ = f"toolu_scripted_{index}"
        values.extend(
            (
                {
                    "kind": "file_call",
                    "id": id_,
                    "name": "read",
                    "call": f"{index:032x}",
                    "action": action,
                },
                {"id": id_, "text": "\x01" * 8191 + "a", "isError": False},
            )
        )
    room = MAX_HISTORY_BYTES - len(canonical_bytes({"prompt": ""})) - 2
    room -= sum(len(canonical_bytes(value)) + 1 for value in values)
    prompt = "\\" * (room // 2) + "a" * (room % 2)
    assert 0 < len(prompt.encode()) <= MAX_PROMPT_BYTES
    wire = canonical_bytes({"kind": "prompt", "nonce": NONCE, "text": prompt})
    assert len(wire) + 1 <= MAX_FRAME_BYTES
    history = FileHistory(prompt)

    for value in values[:-1]:
        history.retain(value)
    with pytest.raises(BridgeRefused):
        history.retain({**values[-1], "text": "\x01" * 8192})
    history.retain(values[-1])
    with pytest.raises(BridgeRefused):
        history.retain({})


@pytest.mark.asyncio
async def test_pi_files_refuse_real_policy_evidence_for_another_static_parent(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    chosen = layers(node=policy(allow=("Write",)))
    responses = (
        tool_stream(MODEL, "write", {"path": "file.txt", "content": "discard"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        unrelated = gate.checkout.path / "unrelated"
        unrelated.mkdir()
        gate.files = PiFileCalls(
            observed,
            context_for(kora_capture),
            chosen,
            (),
            workspace(unrelated),
            "graph.node",
            owner.stage_policy_file,
        )
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert observed.decisions == [PolicyDecision(True, "allowed")]
        assert len(peer.requests) == 1
        assert not (unrelated / "file.txt").exists()
        assert not (gate.checkout.path / "file.txt").exists()
        assert not owner.occupied
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "same_object", [True, False], ids=["resolved-name", "physical-key"]
)
async def test_pi_files_refuse_real_policy_evidence_for_another_static_binding(
    installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    same_object: bool,
) -> None:
    chosen = layers(node=policy(allow=("Write",)))
    responses = (
        tool_stream(MODEL, "write", {"path": "alias.txt", "content": "discard"}),
    )
    async with (
        files_witness(installation, tmp_path, kora_capture, chosen) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses) as peer,
    ):
        checkout = gate.checkout.path
        policy_root = checkout.parent
        checked_name = (
            f"{checkout.name}/contents.txt" if same_object else "contents.txt"
        )
        checked_target = policy_root / checked_name
        prepared_target = checkout / "contents.txt"
        contents = {prepared_target: "original runtime contents"}
        if not same_object:
            contents[checked_target] = "original policy contents"
        for target, original in contents.items():
            target.write_text(original)
        aliases = {
            checkout / "alias.txt": "contents.txt",
            policy_root / "alias.txt": checked_name,
        }
        for alias, spelling in aliases.items():
            alias.symlink_to(spelling)
        checked = checked_target.stat()
        prepared = prepared_target.stat()
        checked_key = (checked.st_dev, checked.st_ino, checked.st_uid)
        prepared_key = (prepared.st_dev, prepared.st_ino, prepared.st_uid)
        received: list[PolicyFileEvidence] = []

        def stage(
            name: PolicyFileTool, path: str, arguments: JsonObject
        ) -> FileOperation:
            execute = owner.stage_policy_file(name, path, arguments)

            async def record(
                evidence: PolicyFileEvidence,
                cutoff: int,
                current: Callable[[], bool],
                bind_stop: FileStopBinding | None,
            ) -> str:
                received.append(evidence)
                return await execute(evidence, cutoff, current, bind_stop)

            return record

        gate.files = PiFileCalls(
            observed,
            context_for(kora_capture),
            chosen,
            (),
            workspace(policy_root),
            "graph.node",
            stage,
        )
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)
        assert await owner.settle(gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS)

        assert observed.decisions == [PolicyDecision(True, "allowed")]
        assert received == [
            PolicyPathEvidence("alias.txt", checked_name, checked_key, None)
        ]
        assert (checked_key == prepared_key) is same_object
        assert (checked_name != "contents.txt") is same_object
        assert {path: path.read_text() for path in contents} == contents
        assert {path: str(path.readlink()) for path in aliases} == aliases
        for target, initial in ((prepared_target, prepared), (checked_target, checked)):
            after = target.stat()
            assert (after.st_dev, after.st_ino, after.st_mtime_ns) == (
                initial.st_dev,
                initial.st_ino,
                initial.st_mtime_ns,
            )
        assert len(peer.requests) == 1
        assert not owner.occupied
        (child,) = owner.gates
        assert child.closed
        gate.assert_reaped()
        (refusal,) = [
            row
            for row in kora_capture.finish()
            if row.get("event") == "runtime.local.scoped_file"
        ]
        assert refusal["outcome"] == "rejected"
        assert refusal["effect"] == "unissued"
        assert refusal["issued"] is False
        assert refusal["released"] is True


@pytest.mark.asyncio
async def test_pi_files_require_complete_provider_response_before_dispatch(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    responses = (tool_stream(MODEL, "read", {"path": "fixture.txt"}),)
    async with (
        files_witness(installation, tmp_path, kora_capture, layers()) as (
            gate,
            owner,
            observed,
        ),
        model_peer(responses=responses, interrupted=True) as peer,
    ):
        target = gate.checkout.path / "fixture.txt"
        target.write_text("original")
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        with pytest.raises(BridgeRefused):
            await gate.prompt(PROMPT)
        await gate.release(natural=False)

        assert observed.requests == []
        assert owner.gates == []
        assert len(peer.requests) == 1
        assert target.read_text() == "original"
        gate.assert_reaped()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["prepared", "terminal", "registered", "registered-original"]
)
async def test_pi_file_stop_and_prepare_keep_original_ownership(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, boundary: str
) -> None:
    barrier = (
        None
        if boundary == "terminal"
        else VerifyBarrier(2 if boundary == "prepared" else 1)
    )
    role = ("-c", HOLD_REVALIDATION) if boundary == "terminal" else ()
    content = "owned-fixture-late-credential"
    name = "owned-file-after-staging.txt"
    path = f"@{name}" if boundary == "registered-original" else name
    marker = path if boundary == "registered-original" else content
    responses = (tool_stream(MODEL, "write", {"path": path, "content": content}),)
    async with (
        files_witness(
            installation, tmp_path, kora_capture, layers(), barrier=barrier, role=role
        ) as (gate, owner, observed),
        model_peer(responses=responses) as peer,
    ):
        target = gate.checkout.path / name
        target.write_text("original")
        hold = gate.checkout.path / "held-revalidation"
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        pending = asyncio.create_task(gate.prompt(PROMPT))
        try:
            async with asyncio.timeout(5):
                if barrier is None:
                    await until(hold.exists)
                else:
                    await barrier.passed.wait()
            assert owner.occupied
            if boundary.startswith("registered"):
                kora_capture.scope.admit(marker)
            elif boundary == "terminal":
                pending.cancel()
            else:
                active = owner.observe_operation()
                assert active is not None
                gate.stop()
                assert active.stopped.is_set()
                assert not active.issued
        finally:
            if barrier is not None:
                barrier.proceed.set()
        with pytest.raises(
            asyncio.CancelledError if boundary == "terminal" else BridgeRefused
        ):
            await pending
        assert await owner.settle(gate.clock.monotonic_ns() + PROCESS_CLEANUP_NS)
        await gate.release(natural=False)

        assert target.read_text() == "original"
        assert observed.decisions == [PolicyDecision(True, "allowed")]
        assert len(peer.requests) == 1
        assert not owner.occupied
        (child,) = owner.gates
        assert child.closed
        gate.assert_reaped()
        diagnostics = kora_capture.finish()
        (record,) = [
            row
            for row in diagnostics
            if row.get("event") == "runtime.local.scoped_file"
        ]
        assert record["issued"] is (boundary == "terminal")
        assert record["effect"] == ("unknown" if boundary == "terminal" else "unissued")
        assert record["outcome"] == (
            "rejected" if boundary.startswith("registered") else "lost"
        )
        assert record["released"] is True
        assert marker not in repr(diagnostics)


class LateReadPolicy(ObservedBashPolicy):
    def __init__(self, release: asyncio.Event, clock: ReceiptWaitClock) -> None:
        super().__init__(release)
        self.clock = clock

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        decision = await super().decide(request, layers, protected_paths, ctx)
        self.clock.expire()
        return decision


class StaleReadPolicy(ObservedBashPolicy):
    def __init__(self, release: asyncio.Event) -> None:
        super().__init__()
        self.stale_entered = asyncio.Event()
        self.stale_release = release
        self.previous: ProtocolContext | None = None

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        previous, self.previous = self.previous, ctx
        if previous is not None:
            self.stale_entered.set()
            await self.stale_release.wait()
        return await super().decide(request, layers, protected_paths, previous or ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["late", "stale"])
async def test_pi_files_refuse_late_or_stale_allow_for_read(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture, receipt: str
) -> None:
    clock = ReceiptWaitClock()
    release = asyncio.Event()
    observer = (
        LateReadPolicy(release, clock)
        if receipt == "late"
        else StaleReadPolicy(release)
    )
    entered = (
        observer.stale_entered
        if isinstance(observer, StaleReadPolicy)
        else observer.entered
    )
    steps = 1 if receipt == "late" else 2
    responses = tuple(
        tool_stream(MODEL, "read", {"path": "file.txt"}, index)
        for index in range(steps)
    )
    async with (
        files_witness(
            installation,
            tmp_path,
            kora_capture,
            layers(),
            observer=observer,
            clock=clock,
        ) as (gate, owner, observed),
        model_peer(responses=responses) as peer,
    ):
        clock.observe(gate.cutoff_ns)
        target = gate.checkout.path / "file.txt"
        target.write_text("original")
        await gate.start(peer.origin)
        await gate.key(kora_capture)

        async def run_prompt() -> None:
            with pytest.raises(BridgeRefused) as refused:
                await gate.prompt(PROMPT)
            if receipt == "late":
                assert refused.value.code == "deadline"

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run_prompt())
            async with asyncio.timeout(5):
                await entered.wait()
            release.set()
        await gate.release(natural=False)

        assert observed.decisions == [PolicyDecision(True, "allowed")] * steps
        assert len(peer.requests) == steps
        assert len(owner.gates) == steps - 1
        assert target.read_text() == "original"
        assert not owner.occupied
        gate.assert_reaped()


class SettledMcpBridge(BridgeChannel):
    observe: Callable[[str], None] | None = None
    _sending_result: bool = False

    async def _send(
        self,
        kind: str,
        require_current: Callable[[], None] | None = None,
        /,
        **fields: str,
    ) -> None:
        if kind == "mcp_result":
            self._sending_result = True
        if (
            self._sending_result
            and require_current is not None
            and self.observe is not None
        ):
            observe = self.observe

            def guarded() -> None:
                require_current()
                observe(kind)

            await super()._send(kind, guarded, **fields)
        else:
            await super()._send(kind, require_current, **fields)
        if kind == "activate":
            self._sending_result = False


@dataclass(frozen=True)
class McpQualification:
    gate: PiGate
    peer: McpWitnessPeer
    scope: CallScope
    decisions: list[tuple[ToolCallRequest, BoundPolicy]]

    def assert_exact_decision(self) -> ToolCallRequest:
        assert len(self.decisions) == 1
        request, _ = self.decisions[0]
        assert request == ToolCallRequest(
            harness="pi",
            tool=MCP_WITNESS_TOOL,
            tool_use_id=BASH_CALL_ID,
            agent_id=None,
            arguments={},
            workspace=self.scope.workspace,
            node_path=self.scope.node_path,
        )
        return request


@asynccontextmanager
async def mcp_witness(
    selected: PiInstallation,
    directory: Path,
    capture: Capture,
    mode: MODE = "allow",
    *,
    deny: bool = False,
    hold_write: bool = False,
    launch_barrier: McpLaunchBarrier | None = None,
) -> AsyncGenerator[McpQualification]:
    async with witness(selected, directory, capture=capture) as gate:
        peer = McpWitnessPeer(
            selected,
            directory.resolve() / "mcp-role",
            gate.clock,
            mode,
            hold_write=hold_write,
            launch_barrier=launch_barrier,
        )
        chosen = layers(
            namespace=policy(deny=(MCP_WITNESS_TOOL,) if deny else ()),
            node=policy(allow=(MCP_WITNESS_TOOL,)),
        )
        scope = CallScope(
            "pi",
            workspace(gate.checkout.path),
            "graph.node",
            chosen,
            ("protected/**",),
            False,
        )
        requests: list[tuple[ToolCallRequest, BoundPolicy]] = []

        def bound(request: ToolCallRequest) -> PolicyClient:
            provider = BoundPolicy(McpWitnessPolicy(request), context_for(capture))
            requests.append((request, provider))
            return provider

        gate.mcp_call = PiMcpWitnessCall(scope, bound, peer.dispatch, gate.clock)
        gate.channel_type = SettledMcpBridge
        try:
            yield McpQualification(gate, peer, scope, requests)
        finally:
            if not gate.closed:
                gate.stop()
            if launch_barrier is not None:
                launch_barrier.release.set()
            await peer.close()


def mcp_responses() -> tuple[bytes, ...]:
    return (tool_stream(MODEL, MCP_WITNESS_TOOL, {}), end_stream(MODEL, 1))


def assert_mcp_diagnostics(
    capture: Capture,
    caplog: pytest.LogCaptureFixture,
    gate: PiGate,
    events: tuple[str, ...],
) -> None:
    records = capture.finish()
    log = tuple(
        record.get("event")
        for record in records
        if str(record.get("event")).startswith("policy.allow_deny.")
    )
    assert log == events
    diagnostics = repr(records) + capture.reader.data.decode() + caplog.text
    for excluded in (
        FIXTURE_KEY,
        AMBIENT,
        PROMPT,
        str(gate.checkout.path),
        BASH_CALL_ID,
        MCP_WITNESS_TOOL,
        RESULT,
        STDERR,
        MALFORMED.decode().strip(),
        "pi-mcp-workspace-canary",
        "SCEDX",
        "jsonrpc",
        "message_start",
        "ValidationError",
        "CONNECTION_CLOSED",
    ):
        assert excluded not in diagnostics


@pytest.mark.asyncio
async def test_pi_mcp_witness_allows_once(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="mcp")
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, "hold") as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        (gate.checkout.path / "fixture").write_text("pi-mcp-workspace-canary")
        await gate.start(model.origin)
        await gate.key(kora_capture)
        assert isinstance(gate.channel, SettledMcpBridge)
        release_at: list[tuple[str, bool]] = []

        def at_boundary(where: str) -> None:
            release_at.append((where, peer.settled))
            if peer.settled:
                peer.assert_reaped()

        def at_request(index: int) -> None:
            if index != 0:
                at_boundary("provider")

        gate.channel.observe = at_boundary
        model.observe_request = at_request
        async with asyncio.TaskGroup() as tasks:
            reply = tasks.create_task(gate.prompt(PROMPT))
            async with asyncio.timeout(5):
                await peer.result_observed.wait()
                await peer.exit_held.wait()
            assert peer.process is not None
            assert peer.process.returncode is None
            assert peer.receipt == b"SCED"
            assert not peer.settled
            assert release_at == []
            assert len(model.requests) == 1
            assert not reply.done()
            peer.release_barrier()

        assert reply.result() == "done"
        assert release_at == [
            ("mcp_result", True),
            ("activate", True),
            ("provider", True),
        ]
        assert peer.stdin is not None
        assert peer.stdin.written == [
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        ]
        assert peer.receipt == b"SCEDX"
        assert len(model.requests) == 2
        for request in model.requests:
            assert request.authorized
            tools = request.document["tools"]
            assert isinstance(tools, list)
            assert len(tools) == 1
            tool = tools[0]
            assert isinstance(tool, dict)
            assert tool["name"] == MCP_WITNESS_TOOL
            assert tool["description"] == DESCRIPTION
            assert tool["input_schema"] == {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            }
        assert tool_result(model.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": BASH_CALL_ID,
            "content": RESULT,
            "is_error": False,
        }
        request = run.assert_exact_decision()
        provider = run.decisions[0][1]
        with pytest.raises(KoraProtocolError) as refused:
            await provider.decide(request, run.scope.layers, run.scope.protected_paths)
        assert refused.value.code == "policy_harness_unsupported"
        assert await gate.release(natural=True) == 0
        gate.assert_reaped()
        assert_mcp_diagnostics(
            kora_capture,
            caplog,
            gate,
            ("policy.allow_deny.allowed", "policy.allow_deny.refused"),
        )


@pytest.mark.asyncio
async def test_pi_mcp_witness_denial_prevents_call(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, deny=True) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        assert await gate.prompt(PROMPT) == "done"
        assert len(model.requests) == 2
        assert tool_result(model.requests[1]) == {
            "type": "tool_result",
            "tool_use_id": BASH_CALL_ID,
            "content": POLICY_DENIED,
            "is_error": True,
        }
        run.assert_exact_decision()
        assert peer.process is None
        assert peer.stdin is None
        assert peer.receipt == b""
        assert await gate.release(natural=True) == 0
        gate.assert_reaped()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.denied",)
        )
        assert "namespace.deny.0" in repr(kora_capture.finish())


async def stopped_mcp_prompt(gate: PiGate) -> None:
    with pytest.raises(BridgeRefused) as refused:
        await gate.prompt(PROMPT)
    assert refused.value.code in ("closed", "stopped")


@pytest.mark.asyncio
async def test_pi_mcp_witness_cancellation_prevents_dispatch(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        mcp_witness(
            mcp_witness_installation, tmp_path, kora_capture, hold_write=True
        ) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopped_mcp_prompt(gate))
            async with asyncio.timeout(5):
                await peer.call_boundary.wait()
            assert peer.initialized
            assert peer.listed
            assert peer.process is not None
            assert peer.process.returncode is None
            gate.stop()
            peer.resume_write()
        peer.assert_reaped()
        assert peer.stdin is not None
        assert peer.stdin.written == [
            "initialize",
            "notifications/initialized",
            "tools/list",
        ]
        assert peer.receipt == b"SX"
        assert not peer.handler_entered.is_set()
        assert not peer.result_observed.is_set()
        assert len(model.requests) == 1
        await gate.release(natural=False)
        gate.assert_reaped()
        run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.asyncio
async def test_pi_mcp_witness_cancellation_joins_original_launch(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    launch = McpLaunchBarrier()
    async with (
        mcp_witness(
            mcp_witness_installation, tmp_path, kora_capture, launch_barrier=launch
        ) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopped_mcp_prompt(gate))
            try:
                async with asyncio.timeout(5):
                    await launch.started.wait()
                    assert launch.process is not None
                    assert launch.process.returncode is None
                    assert launch.exited is not None
                    assert launch.receipts_drained is not None
                    assert peer.process is None
                    assert peer.stdin is not None
                    assert peer.stdin.descriptor is not None

                    gate.stop()

                    assert peer.stdin.descriptor is None
                    with pytest.raises(
                        McpWitnessRefused, match=r"^pi_mcp_witness_refused$"
                    ):
                        await peer.close(gate.clock.monotonic_ns())
                    assert await asyncio.shield(launch.exited) == 0
                    await asyncio.shield(launch.receipts_drained)
                    assert not peer.settled
            finally:
                launch.release.set()
        assert peer.process is launch.process
        peer.assert_reaped()
        assert peer.stdin is not None
        assert peer.stdin.written == []
        assert peer.receipt == b"SX"
        assert not peer.invalid_receipt
        assert not peer.initialized
        assert not peer.result_observed.is_set()
        assert len(model.requests) == 1
        await gate.release(natural=False)
        gate.assert_reaped()
        run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.asyncio
async def test_pi_mcp_witness_lost_result_never_repeats(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, "lost") as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopped_mcp_prompt(gate))
            async with asyncio.timeout(5):
                await peer.handler_entered.wait()
            assert not peer.result_observed.is_set()
            gate.stop()
        peer.assert_reaped()
        assert peer.stdin is not None
        assert peer.stdin.written.count("tools/call") == 1
        assert peer.receipt in (b"SCE", b"SCEX")
        assert not peer.result_observed.is_set()
        assert len(model.requests) == 1
        await gate.release(natural=False)
        gate.assert_reaped()
        run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "premature", [False, True], ids=["mcp-error", "early-terminal"]
)
async def test_pi_mcp_witness_refuses_false_success(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
    premature: bool,
) -> None:
    responses = (end_stream(MODEL),) if premature else mcp_responses()
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, "error") as run,
        model_peer(responses=responses) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        with pytest.raises(BridgeRefused, match=r"^pi_bridge_refused$") as refused:
            await gate.prompt(PROMPT)
        assert refused.value.code == "prompt"
        assert len(model.requests) == 1
        assert not peer.result_observed.is_set()
        await gate.release(natural=False)
        gate.assert_reaped()
        if premature:
            assert peer.process is None
            assert peer.receipt == b""
            assert run.decisions == []
        else:
            assert peer.error_result
            assert peer.receipt == b"SCEX"
            assert peer.stdin is not None
            assert peer.stdin.written.count("tools/call") == 1
            peer.assert_reaped()
            run.assert_exact_decision()
        assert_mcp_diagnostics(
            kora_capture,
            caplog,
            gate,
            () if premature else ("policy.allow_deny.allowed",),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["oversized", "malformed"])
async def test_pi_mcp_witness_refuses_invalid_stdio(
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
    caplog: pytest.LogCaptureFixture,
    mode: MODE,
) -> None:
    caplog.set_level(logging.DEBUG, logger="mcp")
    async with (
        mcp_witness(mcp_witness_installation, tmp_path, kora_capture, mode) as run,
        model_peer(responses=mcp_responses()) as model,
    ):
        gate, peer = run.gate, run.peer
        await gate.start(model.origin)
        await gate.key(kora_capture)
        with pytest.raises(BridgeRefused, match=r"^pi_bridge_refused$") as refused:
            await gate.prompt(PROMPT)
        assert refused.value.code == "prompt"
        assert gate.clock.monotonic_ns() < gate.cutoff_ns
        assert peer.initialized
        assert peer.invalid_stdio
        assert not peer.listed
        assert not peer.result_observed.is_set()
        assert peer.receipt == b"SX"
        assert len(model.requests) == 1
        peer.assert_reaped()
        await gate.release(natural=False)
        gate.assert_reaped()
        assert_mcp_diagnostics(
            kora_capture, caplog, gate, ("policy.allow_deny.allowed",)
        )


@pytest.mark.parametrize("outside_result", [True, False], ids=["envelope", "result"])
def test_pi_mcp_witness_refuses_extra_response_fields(outside_result: bool) -> None:
    result: JsonObject = {
        "content": [{"type": "text", "text": RESULT}],
        "isError": False,
    }
    frame: JsonObject = {"jsonrpc": "2.0", "id": 2, "result": result}
    parsed = parse_mcp_response(canonical_bytes(frame) + b"\n", 2, "tools/call")
    assert (
        parsed.message.model_dump(mode="json", by_alias=True, exclude_unset=True)
        == frame
    )
    target = frame if outside_result else result
    target["fixtureNote"] = "unexpected field"
    with pytest.raises(McpWitnessRefused, match=r"^pi_mcp_witness_refused$"):
        parse_mcp_response(canonical_bytes(frame) + b"\n", 2, "tools/call")


def test_pi_mcp_witness_requires_boolean_in_listed_schema() -> None:
    schema: JsonObject = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    frame: JsonObject = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": MCP_WITNESS_TOOL,
                    "description": DESCRIPTION,
                    "inputSchema": schema,
                }
            ]
        },
    }
    parsed = parse_mcp_response(canonical_bytes(frame) + b"\n", 1, "tools/list")
    assert (
        parsed.message.model_dump(mode="json", by_alias=True, exclude_unset=True)
        == frame
    )
    schema["additionalProperties"] = 0
    with pytest.raises(McpWitnessRefused, match=r"^pi_mcp_witness_refused$"):
        parse_mcp_response(canonical_bytes(frame) + b"\n", 1, "tools/list")


@pytest.mark.asyncio
async def test_pi_mcp_witness_is_excluded_from_ordinary_stage(
    installation: PiInstallation,
    mcp_witness_installation: PiInstallation,
    tmp_path: Path,
    kora_capture: Capture,
) -> None:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 15 * SECOND
    selected = mcp_witness_installation
    digest = selected.witness_digest
    assert digest is not None
    with pytest.raises(InstallationRefused, match=r"^pi_installation_refused$"):
        verify_pi_installation(selected.root, cutoff, clock)
    ordinary_digest = hashlib.sha256(
        (installation.root / "manifest.json").read_bytes()
    ).hexdigest()
    with pytest.raises(InstallationRefused, match=r"^pi_installation_refused$"):
        verify_mcp_witness_installation(
            installation.root, ordinary_digest, cutoff, clock
        )
    with pytest.raises(InstallationRefused, match=r"^pi_installation_refused$"):
        verify_mcp_witness_installation(selected.root, "0" * 64, cutoff, clock)

    async with (
        model_peer() as model,
        witness(installation, tmp_path / "refused", capture=kora_capture) as gate,
    ):
        await gate.connect()
        reader, writer = gate.streams
        challenge = new_operation_id()
        write_peer(
            writer,
            control_wire(
                "init",
                gate.nonce,
                origin=model.origin,
                model=MODEL,
                profile="mcp-witness",
                cutoff=str((1 << 63) - 1),
            ),
        )
        write_peer(writer, control_wire("activate", gate.nonce, challenge=challenge))
        async with asyncio.timeout(5):
            reply = await reader.readuntil(b"\n")
        assert decode_strict_json(reply, MAX_FRAME_BYTES, 1) == {
            "nonce": gate.nonce,
            "challenge": challenge,
            "kind": "failure",
            "code": "startup",
        }
        assert not model.requests
        assert model.connections == 0
        assert await gate.release(natural=True) == 1
        gate.assert_reaped()
        request = ToolCallRequest(
            "pi",
            MCP_WITNESS_TOOL,
            BASH_CALL_ID,
            None,
            {},
            workspace(gate.checkout.path),
            "graph.node",
        )
        with pytest.raises(KoraProtocolError) as refused:
            await BoundPolicy(AllowDenyPolicy(), context_for(kora_capture)).decide(
                request, layers(), ()
            )
        assert refused.value.code == "policy_harness_unsupported"

    with TemporaryDirectory(dir=tmp_path.resolve()) as directory:
        changed = Path(directory) / "mcp-witness"
        if sys.platform == "darwin":
            subprocess.run(
                ("/bin/cp", "-c", "-R", "-P", selected.root, changed), check=True
            )
        else:
            shutil.copytree(selected.root, changed)
        original = verify_mcp_witness_installation(
            changed, digest, clock.monotonic_ns() + 15 * SECOND, clock
        )
        respond = asyncio.Event()
        async with (
            model_peer(responses=mcp_responses(), response_gate=respond) as model,
            mcp_witness(original, tmp_path / "changed", kora_capture) as run,
        ):
            gate, peer = run.gate, run.peer
            await gate.start(model.origin)
            await gate.key(kora_capture)

            async def refused_mismatch() -> None:
                with pytest.raises(
                    BridgeRefused, match=r"^pi_bridge_refused$"
                ) as failure:
                    await gate.prompt(PROMPT)
                assert failure.value.code == "prompt"

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(refused_mismatch())
                try:
                    async with asyncio.timeout(5):
                        await model.received.wait()
                    fixed_peer = changed / "installed/fixture/mcp_witness_peer.py"
                    with fixed_peer.open("ab") as stream:
                        stream.write(b"\n")
                finally:
                    respond.set()
            run.assert_exact_decision()
            assert len(model.requests) == 1
            assert peer.process is None
            assert peer.receipt == b""
            assert peer.stdin is not None
            assert peer.stdin.written == []
            assert peer.stdin.descriptor is None
            await gate.release(natural=False)
            gate.assert_reaped()
    assert not changed.exists()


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


def verify_pi_read_started(
    observed: PiReadObserved, runner: int, started: NativeIdentityReader
) -> None:
    assert observed.sdk.process.pid != observed.read.process.pid
    for registration in (observed.sdk, observed.read):
        child = started.read(registration.process.pid).process
        assert child is not None
        assert not child.dead
        assert child.identity == registration.process
        assert child.parent_pid == runner
        assert child.process_group_id == registration.process_group_id
        assert child.session_id == registration.session_id
        assert child.process_group_id == child.session_id == child.identity.pid


async def installed_pi_read(
    installed: InstalledTooling, stage: Path, witness: Path, mode: str
) -> None:
    home = witness / "home"
    home.mkdir(mode=0o700)
    config = witness / "config.json"
    config.write_text('{"prefix":"installed-"}')
    feedback = witness / "feedback"
    data = witness / "data.json"
    data.write_text(json.dumps({"feedback": str(feedback)}))
    scan = DirectoryAnchor.open_path(stage)
    try:
        identity = scan.identity
    finally:
        scan.close()
    manifest = (stage.parent / "ordinary-manifest.sha256").read_text().strip()
    model_ready = asyncio.Event()
    peer = ModelPeer(
        response_gate=model_ready,
        responses=(
            tool_stream(MODEL, "read", {"path": PI_READ_FILE}),
            end_stream(MODEL, 1),
        ),
        key=PI_READ_KEY,
    )
    loop = asyncio.get_running_loop()
    reader = NativeIdentityReader()
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reports,
    ):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        _, port = cast(tuple[str, int], listener.getsockname())
        server = await asyncio.start_server(
            peer.accept, sock=listener.dup(), limit=16384
        )
        reports.bind(str(feedback))
        reports.listen()
        reports.setblocking(False)
        outside = reader.read(os.getpid()).process
        assert outside is not None
        socket_stat = feedback.lstat()
        metadata = os.fstat(listener.fileno())
        inputs = PiReadInputs(
            installation=str(stage),
            identity=identity,
            manifest="0" * 64 if mode == "substituted" else manifest,
            port=port,
            feedback=str(feedback),
            feedback_identity=FileIdentity(
                name=feedback.name,
                device=socket_stat.st_dev,
                inode=socket_stat.st_ino,
                owner_uid=socket_stat.st_uid,
            ),
            feedback_owner=outside.identity,
        )
        environment = installed.environment({"HOME": str(home)})
        reading, writing = os.pipe()
        try:
            if mode == "ordinary":
                environment["KORA_CONFORMANCE_PI_READ_FD"] = str(reading)
                argv = installed.command(
                    "conformance",
                    "harness",
                    "launching",
                    "--config",
                    str(config),
                    "--fixtures",
                    PI_READ_FIXTURES,
                    "--fixture-data",
                    str(data),
                )
                inherited = (reading,)
            else:
                receipt = json.dumps(
                    {
                        "inputs": inputs.model_dump(mode="json"),
                        "listener": [metadata.st_dev, metadata.st_ino, metadata.st_uid],
                        "descriptor": listener.fileno(),
                    }
                )
                launcher = {
                    "before_checkpoint": (
                        "-c",
                        "from kora_tooling_fixture.pi_lifetime_recovery_parent import "
                        "main, BeforeSettlementCommand\n"
                        "raise SystemExit(main(BeforeSettlementCommand))",
                    ),
                    "late_unknown": (
                        "-c",
                        "from kora_tooling_fixture.pi_lifetime_parent import "
                        "main, RetainedSettlementCommand\n"
                        "raise SystemExit(main(RetainedSettlementCommand))",
                    ),
                    "recovery": (
                        "-m",
                        "kora_tooling_fixture.pi_lifetime_recovery_parent",
                    ),
                }.get(mode, ("-m", "kora_tooling_fixture.pi_lifetime_parent"))
                argv = [
                    str(installed.python),
                    "-I",
                    *launcher,
                    receipt,
                    str(config),
                    str(data),
                ]
                inherited = (listener.fileno(),)
            async with server:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=installed.outside,
                    env=environment,
                    pass_fds=inherited,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                finished = asyncio.create_task(process.communicate())
                timeout = asyncio.timeout(45)
                complete_remaining_ms: int | None = None
                ack_remaining_ms: int | None = None
                try:
                    async with timeout:
                        deadline = timeout.when()
                        assert deadline is not None
                        if mode in ("ordinary", "substituted"):
                            stdout, stderr = await asyncio.shield(finished)
                            report = CommandResult.model_validate_json(stdout)
                            assert report.outcome is OriginalOutcome.FAILED, stderr
                            assert process.returncode == report.exit_code
                            assert peer.connections == 0
                            if mode == "ordinary":
                                assert report.cleanup is not None
                                assert report.cleanup.state is CleanupOutcome.CLOSED
                                assert b'"reason":"identity_mismatch"' in stderr
                            else:
                                assert report.cleanup is None
                            assert not (witness / "sockets").exists() or not tuple(
                                (witness / "sockets").iterdir()
                            )
                            return
                        fixture, payload = await receive_staged_pi_report(
                            reports, finished
                        )
                        with fixture:
                            report_data = decode_strict_json(payload, 8192, 4)
                            assert isinstance(report_data, dict)
                            pid, runner, root = (
                                report_data["fixture"],
                                report_data["runner"],
                                report_data["root"],
                            )
                            assert isinstance(pid, int)
                            assert isinstance(runner, int)
                            assert isinstance(root, str)
                            model_ready.set()
                            prepared, payload = await receive_staged_pi_report(
                                reports, finished
                            )
                            with prepared:
                                observed = PiReadObserved.model_validate_json(payload)
                                verify_pi_read_started(observed, runner, reader)
                                assert len(peer.requests) == 1
                                if mode == "exit":
                                    await loop.sock_sendall(fixture, b"x")
                                else:
                                    clock = SystemClock()
                                    channel = BoundedChannel(prepared, clock)
                                    operation = observed.read.acquisition_operation_id
                                    await channel.write_frame(
                                        b"commit:" + operation.encode(),
                                        clock.monotonic_ns() + SECOND,
                                    )
                                    complete, payload = await receive_staged_pi_report(
                                        reports, finished
                                    )
                                    with complete:
                                        assert payload == b"complete\n"
                                        complete_remaining_ms = round(
                                            (deadline - loop.time()) * 1000
                                        )
                                    await loop.sock_sendall(fixture, b"a")
                                    ack_remaining_ms = round(
                                        (deadline - loop.time()) * 1000
                                    )
                                stdout, stderr = await asyncio.shield(finished)
                        if mode in ("before_checkpoint", "recovery"):
                            assert process.returncode == -signal.SIGKILL
                            assert not stdout
                            await recover_installed_pi_read(
                                installed,
                                environment,
                                Path(root),
                                observed,
                                durable=mode == "recovery",
                                exercise_replaced_tree=mode == "recovery",
                            )
                            assert len(peer.requests) == 2
                            read = tool_result(peer.requests[-1])
                            assert read["content"] == PI_READ_TEXT
                            assert read["is_error"] is False
                            return
                        report = CommandResult.model_validate_json(stdout)
                        assert report.cleanup is not None, stderr
                        if mode == "late_unknown":
                            assert report.cleanup.state is CleanupOutcome.UNKNOWN
                            assert report.reason == "cleanup_unknown"
                            assert process.returncode == report.exit_code
                            assert report.exit_code != 0
                            await recover_installed_pi_read(
                                installed,
                                environment,
                                Path(root),
                                observed,
                                durable=True,
                            )
                            return
                        assert report.cleanup.state is CleanupOutcome.CLOSED, (
                            report,
                            stderr,
                        )
                        assert not Path(root).exists()
                        assert not tuple((witness / "sockets").iterdir())
                        assert process.returncode == report.exit_code
                        for registration in (observed.sdk, observed.read):
                            assert_gone(registration.process)
                            group = reader.group(registration.process_group_id)
                            assert group.state is IdentityState.PRESENT
                            assert not group.members
                        assert all(request.authorized for request in peer.requests)
                        if mode == "exit":
                            assert report.outcome is OriginalOutcome.FAILED
                            assert len(peer.requests) == 1
                        else:
                            assert report.outcome is OriginalOutcome.COMPLETE
                            assert report.completed == report.expected == 10
                            assert len(peer.requests) == 2
                            result = tool_result(peer.requests[-1])
                            assert result["tool_use_id"] == "toolu_scripted_0"
                            assert result["content"] == PI_READ_TEXT
                            assert result["is_error"] is False
                except TimeoutError as failure:
                    if mode == "success" and timeout.expired():
                        stdout_eof = (
                            None if process.stdout is None else process.stdout.at_eof()
                        )
                        stderr_eof = (
                            None if process.stderr is None else process.stderr.at_eof()
                        )
                        failure.add_note(
                            f"complete_remaining_ms={complete_remaining_ms} "
                            f"ack_remaining_ms={ack_remaining_ms} "
                            f"returncode={process.returncode} "
                            f"communicate_done={finished.done()} "
                            f"communicate_cancelled={finished.cancelled()} "
                            f"stdout_eof={stdout_eof} stderr_eof={stderr_eof}"
                        )
                    raise
                finally:
                    if process.returncode is None:
                        process.send_signal(signal.SIGTERM)
                    await asyncio.wait_for(asyncio.shield(finished), 16)
                    model_ready.set()
                    await asyncio.gather(*peer.tasks)
        finally:
            os.close(reading)
            os.close(writing)


async def recover_installed_pi_read(
    installed: InstalledTooling,
    environment: dict[str, str],
    root: Path,
    observed: PiReadObserved,
    *,
    durable: bool,
    exercise_replaced_tree: bool = False,
) -> None:
    assert root.is_dir()
    journal = JournalSnapshot.model_validate_json(
        (root.parent / "journal").read_bytes()
    )
    (tree,) = [entry for entry in journal.entries if entry.resource_id == root.name]
    assert tree.state is ResourceState.ACTIVE
    (domain,) = [
        entry for entry in journal.entries if entry.parent_resource_id == root.name
    ]
    assert isinstance(domain.registration, LocalRuntimeRegistration)
    expected = ResourceState.CLOSED if durable else ResourceState.ACTIVE
    assert domain.state is expected
    roles = [
        entry
        for entry in journal.entries
        if entry.parent_resource_id == domain.resource_id
    ]
    assert len(roles) == 2
    registrations = [entry.registration for entry in roles]
    assert observed.sdk in registrations
    assert observed.read in registrations
    assert all(entry.state is expected for entry in roles)
    if exercise_replaced_tree:
        retained = root.with_name(root.name + "-retained")
        original = root.stat()
        root.rename(retained)
        root.mkdir(mode=0o700)
        marker = root / "outside-owner"
        marker.write_bytes(b"test-owned substitute")
        try:
            result = await installed_pi_cleanup(
                installed, environment, journal.invocation_id
            )
            assert result.state is CleanupOutcome.UNKNOWN
            assert result.cleanup_reference == CleanupReference(
                invocation_id=journal.invocation_id
            )
            assert marker.read_bytes() == b"test-owned substitute"
            retained_identity = retained.stat()
            assert (retained_identity.st_dev, retained_identity.st_ino) == (
                original.st_dev,
                original.st_ino,
            )
            snapshot = JournalSnapshot.model_validate_json(
                (root.parent / "journal").read_bytes()
            )
            closed = {entry.resource_id: entry for entry in snapshot.entries}
            for process in (domain, *roles):
                assert closed[process.resource_id] == process
            assert closed[tree.resource_id].state is not ResourceState.CLOSED
        finally:
            marker.unlink(missing_ok=True)
            if root.exists():
                root.rmdir()
            if retained.exists():
                retained.rename(root)
    result = await installed_pi_cleanup(installed, environment, journal.invocation_id)
    if durable:
        assert result.state is CleanupOutcome.CLOSED
        assert not root.parent.exists()
    else:
        assert result.state is CleanupOutcome.UNKNOWN
        assert result.cleanup_reference == CleanupReference(
            invocation_id=journal.invocation_id
        )
        assert root.is_dir()
        retained_snapshot = JournalSnapshot.model_validate_json(
            (root.parent / "journal").read_bytes()
        )
        (uncertain,) = [
            entry
            for entry in retained_snapshot.entries
            if entry.resource_id == domain.resource_id
        ]
        assert uncertain.registration == domain.registration
        assert uncertain.state is not ResourceState.CLOSED


async def installed_pi_cleanup(
    installed: InstalledTooling,
    environment: dict[str, str],
    invocation_id: InvocationId,
) -> ClosureReport:
    recovery = await asyncio.create_subprocess_exec(
        *installed.command("conformance", "cleanup", invocation_id),
        cwd=installed.outside,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await recovery.communicate()
        result = CommandResult.model_validate_json(stdout)
        assert result.invocation_id == invocation_id, stderr
        assert result.cleanup is not None, stderr
        expected = 0 if result.cleanup.state is CleanupOutcome.CLOSED else 1
        assert recovery.returncode == result.exit_code == expected, stderr
        return result.cleanup
    finally:
        if recovery.returncode is None:
            recovery.terminate()
            await asyncio.wait_for(recovery.communicate(), 16)


@pytest.mark.asyncio
async def test_installed_pi_read_closes_the_original_sdk_and_file_helper(
    installed_conformance: InstalledTooling, stage_path: Path
) -> None:
    with TemporaryDirectory(prefix="kora-pi-read-", dir="/tmp") as temporary:
        for mode in (
            "success",
            "exit",
            "ordinary",
            "substituted",
            "recovery",
            "before_checkpoint",
            "late_unknown",
        ):
            witness = Path(temporary).resolve() / mode
            witness.mkdir(mode=0o700)
            await installed_pi_read(installed_conformance, stage_path, witness, mode)


async def pi_sequence_report(
    listener: socket.socket, finished: asyncio.Task[tuple[bytes, bytes]]
) -> tuple[socket.socket, JsonObject]:
    endpoint, payload = await receive_staged_pi_report(listener, finished)
    if payload == b"complete\n":
        return endpoint, {"complete": True}
    decoded = decode_strict_json(payload, 8192, 12)
    assert isinstance(decoded, dict)
    return endpoint, decoded


async def observe_pi_sequence(
    reports: socket.socket,
    process: asyncio.subprocess.Process,
    finished: asyncio.Task[tuple[bytes, bytes]],
    response: asyncio.Event,
    received: asyncio.Event,
    mode: str,
) -> tuple[Path, Path | None, tuple[ProcessRegistration, ...]]:
    loop = asyncio.get_running_loop()
    reader = NativeIdentityReader()
    endpoint, first = await pi_sequence_report(reports, finished)
    with endpoint:
        assert first["attempt"] == PI_TEXT_ATTEMPTS[0]
        runner = first["runner"]
        assert isinstance(runner, int)
        original = reader.read(runner).process
        assert original is not None
        root_value = first["root"]
        assert isinstance(root_value, str)
        root = Path(root_value)
        await received.wait()
        if mode == "repeat":
            response.set()
            first_complete, body = await pi_sequence_report(reports, finished)
            with first_complete:
                assert body == {"complete": True}
                await loop.sock_sendall(first_complete, b"a")
        await loop.sock_sendall(endpoint, b"a")
        if mode == "repeat":
            return root, None, ()

    originals: list[ProcessRegistration] = []
    with ExitStack() as resources:
        if mode in ("success", "stop", "scoped_stop", "publication_stop"):
            response.set()
            held: socket.socket | None = None
            waiting: JsonObject | None = None
            while held is None or waiting is None:
                endpoint, report = await pi_sequence_report(reports, finished)
                resources.enter_context(endpoint)
                if "waiting" in report:
                    if report["fenced"] is True:
                        waiting = report
                else:
                    assert report == {"complete": True}
                    held = endpoint
            assert waiting["runner"] == runner
            running = reader.read(runner).process
            assert running is not None
            assert running.identity == original.identity
            originals.append(ProcessRegistration.model_validate(waiting["sdk"]))
            next_value = waiting["next"]
            assert isinstance(next_value, str)
            next_root = root.parent / next_value
            assert root != next_root
            if mode == "stop":
                process.terminate()
            if mode in ("stop", "scoped_stop"):
                stopped, report = await pi_sequence_report(reports, finished)
                with stopped:
                    assert report == {"staged_stop": True}
            await loop.sock_sendall(held, b"a")
            if mode == "publication_stop":
                stopped, report = await pi_sequence_report(reports, finished)
                with stopped:
                    assert report == {"publication_stop": True}
        else:
            endpoint, waiting = await pi_sequence_report(reports, finished)
            with endpoint:
                assert waiting["fenced"] is False
                assert waiting["waiting"] == PI_TEXT_ATTEMPTS[1]
                assert waiting["runner"] == runner
                running = reader.read(runner).process
                assert running is not None
                assert running.identity == original.identity
                sdk = ProcessRegistration.model_validate(waiting["sdk"])
                originals.append(sdk)
                next_value = waiting["next"]
                assert isinstance(next_value, str)
                next_root = root.parent / next_value
                os.kill(runner, signal.SIGKILL)
            response.set()

        if mode == "success":
            started = False
            completed = False
            while not started or not completed or len(originals) != 2:
                endpoint, report = await pi_sequence_report(reports, finished)
                with endpoint:
                    if "fixture" in report:
                        assert report["attempt"] == PI_TEXT_ATTEMPTS[1]
                        assert report["root"] == str(next_root)
                        assert report["runner"] != runner
                        assert_gone(original.identity)
                        await loop.sock_sendall(endpoint, b"a")
                        started = True
                    elif "confirmed" in report:
                        assert report["confirmed"] == PI_TEXT_ATTEMPTS[1]
                        sdk = ProcessRegistration.model_validate(report["sdk"])
                        assert sdk.process != originals[0].process
                        assert (
                            sdk.acquisition_operation_id
                            != originals[0].acquisition_operation_id
                        )
                        originals.append(sdk)
                    else:
                        assert report == {"complete": True}
                        await loop.sock_sendall(endpoint, b"a")
                        completed = True
    return root, next_root, tuple(originals)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "unknown",
        "stop",
        "scoped_stop",
        "publication_stop",
        "repeat",
        "ordinary",
    ],
)
async def test_installed_pi_sequence_admits_after_original_settlement(
    installed_conformance: InstalledTooling, stage_path: Path, mode: str
) -> None:
    with TemporaryDirectory(prefix="kora-pi-seq-", dir="/tmp") as temporary:
        workspace = Path(temporary).resolve()
        home = workspace / "home"
        home.mkdir(mode=0o700)
        config = workspace / "config.json"
        config.write_text('{"prefix":"installed-"}')
        data = workspace / "data.json"
        feedback = workspace / "feedback"
        fixture_data = {"feedback": str(feedback)}
        if mode == "repeat":
            fixture_data["mode"] = mode
        data.write_text(json.dumps(fixture_data))
        response = asyncio.Event()
        model = ModelPeer(response_gate=response, key=PI_READ_KEY)
        reader = NativeIdentityReader()
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reports,
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            _, port = cast(tuple[str, int], listener.getsockname())
            server = await asyncio.start_server(
                model.accept, sock=listener.dup(), limit=16384
            )
            reports.bind(str(feedback))
            reports.listen()
            reports.setblocking(False)
            listening = os.fstat(listener.fileno())
            outside = reader.read(os.getpid()).process
            assert outside is not None
            feedback_entry = feedback.lstat()
            stage = DirectoryAnchor.open_path(stage_path)
            try:
                inputs = PiReadInputs(
                    installation=str(stage_path),
                    identity=stage.identity,
                    manifest=(stage_path.parent / "ordinary-manifest.sha256")
                    .read_text()
                    .strip(),
                    port=port,
                    feedback=str(feedback),
                    feedback_identity=FileIdentity(
                        name=feedback.name,
                        device=feedback_entry.st_dev,
                        inode=feedback_entry.st_ino,
                        owner_uid=feedback_entry.st_uid,
                    ),
                    feedback_owner=outside.identity,
                )
            finally:
                stage.close()
            environment = installed_conformance.environment({"HOME": str(home)})
            if mode == "ordinary":
                argv = installed_conformance.command(
                    "conformance",
                    "harness",
                    "launching",
                    "--fixtures",
                    PI_TEXT_FIXTURES,
                    "--config",
                    str(config),
                    "--fixture-data",
                    str(data),
                    "--harness-output-profile",
                    "terminal-text",
                )
                pass_fds: tuple[int, ...] = ()
            else:
                command = {
                    "scoped_stop": "ScopedStopCommand",
                    "publication_stop": "PublicationStopCommand",
                }.get(mode)
                program = (
                    (
                        "-c",
                        "from kora_tooling_fixture.pi_lifetime_sequence_parent import "
                        f"main, {command}\n"
                        "raise SystemExit("
                        f"main({command}, pi_text_sequence=True))",
                    )
                    if command is not None
                    else ("-m", "kora_tooling_fixture.pi_lifetime_sequence_parent")
                )
                argv = (
                    str(installed_conformance.python),
                    "-I",
                    *program,
                    json.dumps(
                        {
                            "inputs": inputs.model_dump(mode="json"),
                            "descriptor": listener.fileno(),
                            "listener": (
                                listening.st_dev,
                                listening.st_ino,
                                listening.st_uid,
                            ),
                        }
                    ),
                    str(config),
                    str(data),
                )
                pass_fds = (listener.fileno(),)
            async with server, asyncio.timeout(55):
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    env=environment,
                    pass_fds=pass_fds,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                finished = asyncio.create_task(process.communicate())
                try:
                    observation = None
                    if mode != "ordinary":
                        observation = await observe_pi_sequence(
                            reports, process, finished, response, model.received, mode
                        )
                    stdout, stderr = await asyncio.shield(finished)
                    result = CommandResult.model_validate_json(stdout)
                    assert result.cleanup is not None
                    assert PI_READ_KEY.encode() not in stdout + stderr
                    if mode == "success":
                        assert observation is not None
                        root, next_root, originals = observation
                        assert next_root is not None
                        assert process.returncode == 0, (stdout, stderr)
                        assert (result.completed, result.expected) == (10, 10)
                        assert result.cleanup.state is CleanupOutcome.CLOSED
                        assert not root.exists()
                        assert not next_root.exists()
                        assert len(originals) == 2
                        for native in originals:
                            assert reader.read(native.process.pid).process is None
                        assert [
                            request.document["messages"] for request in model.requests
                        ] == [
                            [
                                {
                                    "role": "user",
                                    "content": [{"type": "text", "text": attempt}],
                                }
                            ]
                            for attempt in PI_TEXT_ATTEMPTS
                        ]
                        assert all(
                            not request.document.get("tools")
                            for request in model.requests
                        )
                    else:
                        assert process.returncode != 0, (stdout, stderr)
                        assert len(model.requests) <= (0 if mode == "ordinary" else 1)
                        if mode == "unknown":
                            assert observation is not None
                            root = observation[0]
                            assert result.cleanup.state is CleanupOutcome.UNKNOWN
                            assert root.is_dir()
                        if mode in ("stop", "scoped_stop", "publication_stop"):
                            assert observation is not None
                            root, next_root, _ = observation
                            assert next_root is not None
                            assert result.outcome is (
                                OriginalOutcome.CANCELLED
                                if mode == "stop"
                                else OriginalOutcome.FAILED
                            )
                            assert result.cleanup.state is CleanupOutcome.CLOSED
                            assert not root.exists()
                            assert not next_root.exists()
                finally:
                    response.set()
                    if process.returncode is None:
                        process.terminate()
                    await asyncio.wait_for(asyncio.shield(finished), 18)
                    await asyncio.gather(*model.tasks)


class StagedIntentOwner(ParentLifetime):
    def cleanup_waits_for_registration(self) -> bool:
        return self._cleanup_pending(self.invocation_cleanup.selected)

    async def receive_role(
        self, parent: ResourceId, original: ProcessRegistration, channel: BoundedChannel
    ) -> None:
        await self._register_pi_role(
            self.records[parent],
            original,
            channel,
            "sdk",
            await channel.read_frame(self.deadline(), 256),
            self.deadline(),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("registration", ["lost", "previous", "stopped"])
async def test_staged_pi_intent_needs_current_registration_and_live_admission(
    tmp_path: Path, registration: str, kora_capture: Capture
) -> None:
    clock = ControlledLifetimeClock()
    owner = StagedIntentOwner(
        clock=clock, limits=limits(), launcher=installed_launcher(tmp_path)
    )
    runtime: LocalRuntime | None = None
    sockets = TemporaryDirectory(prefix="kora-pi-gate-", dir="/tmp")
    try:
        tree = await owner.reserve(
            ReservationRequest(
                operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
            )
        )
        acquired = await owner.acquire(
            tree.token, new_operation_id(), TemporaryTreeRequest()
        )
        await owner.acknowledge(tree.token, acquired.operation_id, acquired.revision)
        original_root = acquired.registration
        assert isinstance(original_root, TemporaryTreeRegistration)
        path, _ = retained_journal(tmp_path, owner.invocation_id)
        root = path.parent / tree.token.resource_id
        (root / "checkout").mkdir(mode=0o700)
        context = replace(
            context_for(kora_capture), attempt_id=None, request_digest=None
        )
        runtime = await LocalRuntime.open(
            LocalRuntimeConfiguration(state_root=str(root)),
            context,
            socket_directory=Path(sockets.name).resolve() / "s",
            conformance=(owner, original_root),
        )
        here = NativeIdentityReader().read(os.getpid()).process
        assert here is not None
        workload = pi_read_workload(root, runtime.execution_domain_id, here.identity)
        async with asyncio.timeout(15):
            await runtime.submit(
                workload.model_copy(
                    update={
                        "kind": "command",
                        "resolved_config": JsonObjectField(
                            {
                                "cmd": [sys.executable, "-I", "-c", "pass"],
                                "workspace": {"repo": "local"},
                            }
                        ),
                    }
                ),
                context,
            )
        runtime_record = next(
            record
            for record in owner.records.values()
            if record.entry.kind is ResourceKind.LOCAL_RUNTIME_DOMAIN
        )
        original_runtime = runtime_record.entry.registration
        assert isinstance(original_runtime, LocalRuntimeRegistration)
        original = original_runtime.runner
        if registration != "lost":
            original = ProcessRegistration(
                process=here.identity,
                acquisition_operation_id=new_operation_id(),
                process_group_id=here.process_group_id,
                session_id=here.session_id,
            )
        intent = PiReadIntent(role="sdk", operation=new_operation_id())
        outside, inside = socket.socketpair()
        with outside, inside:
            controller = BoundedChannel(outside, clock)
            supervisor = BoundedChannel(inside, clock)
            receiving = asyncio.create_task(
                owner.receive_role(
                    runtime_record.entry.resource_id, original, controller
                )
            )
            try:
                await supervisor.write_frame(
                    intent.model_dump_json().encode(), owner.deadline()
                )
                assert await supervisor.read_frame(
                    owner.deadline(), 256
                ) == intent.acknowledgement("intent")
                path, snapshot = retained_journal(tmp_path, owner.invocation_id)
                pending = next(
                    entry
                    for entry in snapshot.entries
                    if entry.acquisition_id == intent.operation
                )
                assert pending.parent_resource_id == runtime_record.entry.resource_id
                assert pending.state is ResourceState.ACQUIRING
                assert pending.registration is None
                if registration != "lost":
                    working = owner.records[tree.token.resource_id].directory
                    assert working is not None
                    gate = start_gated(
                        ProcessLaunch(
                            executable=sys.executable,
                            argv=(sys.executable, "-I", "-c", "raise SystemExit(88)"),
                            environment=(),
                            working_directory_resource_id=tree.token.resource_id,
                            stdin=None,
                            stdout=None,
                            stderr=None,
                            domain=ProcessDomain.DETACHED,
                        ),
                        intent.operation,
                        working.descriptor,
                        owner.deadline(),
                        clock,
                        NativeIdentityReader(clock=clock),
                        wait_owner=AdoptedReaper(),
                    )
                    try:
                        current = await gate.prepare()
                        if registration == "stopped":
                            owner.request_close(None)
                            reported = current
                            reason = LifetimeReason.EFFECT_UNSETTLED
                        else:
                            previous = original_runtime.runner.acquisition_operation_id
                            reported = current.model_copy(
                                update={"acquisition_operation_id": previous}
                            )
                            reason = LifetimeReason.IDENTITY_MISMATCH
                        await supervisor.write_frame(
                            reported.model_dump_json().encode(), owner.deadline()
                        )
                        with pytest.raises(LifetimeError) as refused:
                            await receiving
                        assert refused.value.reason is reason
                    finally:
                        status = await gate.release_unactivated(owner.deadline())
                        assert status != 88
                    if registration == "stopped":
                        assert (
                            owner.records[pending.resource_id].entry.registration
                            == current
                        )
                        return
                else:
                    supervisor.close()
                    with pytest.raises(ChannelError) as refused:
                        await receiving
                    assert refused.value.reason is ChannelFailure.CLOSED
                assert owner.records[pending.resource_id].entry.registration is None
            finally:
                if not receiving.done():
                    receiving.cancel()
                    await asyncio.gather(receiving, return_exceptions=True)
        closed = owner.request_close(None)
        assert runtime_record.supervision is not None
        await asyncio.wait_for(runtime_record.supervision, 5)
        assert runtime_record.supervisor is not None
        assert runtime_record.supervisor.confirmed
        assert owner.cleanup_waits_for_registration()
        assert not closed.done()
        await dispose_test_owner(owner, clock)
        assert closed.result().state is CleanupOutcome.UNKNOWN
        assert path.is_file()
        retained = root.stat()
        assert (retained.st_dev, retained.st_ino, retained.st_uid) == (
            original_root.device,
            original_root.inode,
            original_root.owner_uid,
        )
    finally:
        try:
            if runtime is not None:
                await runtime.close()
            await dispose_test_owner(owner, clock)
        finally:
            sockets.cleanup()
