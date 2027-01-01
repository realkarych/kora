import asyncio
import math
import os
import secrets
import shutil
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Literal

from kora.ir.json import JsonObject
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.chatgpt import DISABLED_FEATURES
from kora.plugins.harness.codex.launch_configuration import (
    BUILTIN_EXECUTOR,
    PROVIDER_KEY,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.personal import (
    FRAME_BYTES,
    finish_gate,
    joined,
)
from kora.plugins.harness.codex.personal_closure import CodexClosure
from kora.plugins.harness.codex.team import TeamTurnRefused, team_turn
from kora.plugins.runtime.local.command_stop import CommandDomainStop, StopOutcome
from kora.protocols.evidence import EvidenceScope
from kora.protocols.harness import SessionResult
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    ProcessRegistration,
    new_operation_id,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.filesystem import FilesystemError
from kora.runner.identity import NativeIdentityReader
from kora.runner.processes import GatedProcess, start_gated

MODEL = "gpt-5.4"
SANDBOX = "/usr/bin/sandbox-exec"
MARKER = "KORA_TEAM_PROCESS"
PROFILE = """(version 1)
(deny default)
(import "dyld-support.sb")
(allow file-read-metadata (path-ancestors (param "BIN")))
(allow process-exec (literal (param "BIN")))
(allow file-read* file-map-executable
    (subpath "/System") (subpath "/usr/lib") (literal (param "BIN")))
(allow file-read* file-write* (subpath (param "DATA")) (literal "/dev/null"))
(allow file-read* (literal "/dev/urandom") (literal "/dev/random"))
(allow sysctl-read)
{resources}
(allow network-outbound (remote tcp "localhost:{port}"))
"""
_CODEX_RESOURCES = """
(allow ipc-posix-shm-read-data (ipc-posix-name-prefix "apple.cfprefs."))
(allow mach-lookup (local-name "com.apple.cfprefsd.agent")
    (global-name "com.apple.cfprefsd.daemon") (global-name "com.apple.cfprefsd.agent"))
(allow file-read* (literal "/etc") (subpath "/private/etc/codex"))"""
_PI_RESOURCES = '(allow file-read* (subpath "/usr/share/icu"))'


@dataclass(frozen=True, slots=True)
class OfflineEndpoint:
    port: int
    authenticated: asyncio.Event


OfflineResponses = Callable[[str], AbstractAsyncContextManager[OfflineEndpoint]]


def sandbox_launch(
    executable: Path,
    data: Path,
    port: int,
    marker: str,
    *,
    harness: Literal["codex", "pi"],
    arguments: tuple[str, ...],
    variables: dict[str, str],
) -> ProcessLaunch:
    if type(port) is not int or not 1024 <= port <= 65535:
        raise TeamTurnRefused()
    environment = {
        **variables,
        "HOME": str(data / "home"),
        "TMPDIR": str(data / "tmp"),
        "PATH": "/usr/bin:/bin",
        MARKER: marker,
    }
    resources = _CODEX_RESOURCES if harness == "codex" else _PI_RESOURCES
    return ProcessLaunch(
        executable=SANDBOX,
        argv=(
            SANDBOX,
            "-D",
            f"BIN={executable}",
            "-D",
            f"DATA={data}",
            "-p",
            PROFILE.format(port=port, resources=resources),
            str(executable),
            *arguments,
        ),
        environment=tuple(
            EnvironmentVariable(name=name, value=value)
            for name, value in environment.items()
        ),
        working_directory_resource_id=new_operation_id(),
        stdin=None,
        stdout=None,
        stderr=None,
        domain=ProcessDomain.DETACHED,
    )


def isolated_launch(
    executable: Path, data: Path, port: int, credential: str, marker: str
) -> ProcessLaunch:
    options = (
        'approval_policy="on-request"',
        'shell_environment_policy.inherit="none"',
        'history.persistence="none"',
        "include_environment_context=false",
        "include_apps_instructions=false",
        "skills.include_instructions=false",
        "skills.bundled.enabled=false",
        "notify=[]",
    )
    return sandbox_launch(
        executable,
        data,
        port,
        marker,
        harness="codex",
        arguments=(
            "app-server",
            "--listen",
            "stdio://",
            "--strict-config",
            *(arg for value in options for arg in ("-c", value)),
            *(arg for name in DISABLED_FEATURES for arg in ("--disable", name)),
        ),
        variables={
            "CODEX_HOME": str(data / "codex"),
            "CODEX_SQLITE_HOME": str(data),
            "SHELL": "/bin/bash",
            BUILTIN_EXECUTOR: "none",
            PROVIDER_KEY: credential,
        },
    )


@dataclass(slots=True, repr=False)
class Sweep:
    marker: str
    baseline: dict[int, int]
    confirmed: bool = False

    def require_empty(self, registration: ProcessRegistration) -> None:
        clock = SystemClock()
        domain = CommandDomainStop(
            registration.process_group_id,
            f"{MARKER}={self.marker}".encode(),
            clock,
            lambda: None,
            self.baseline,
            leader=registration.process,
        )
        if (
            domain.confirm(clock.monotonic_ns() + 5_000_000_000)
            != StopOutcome.CONFIRMED
        ):
            raise FilesystemError("shutdown_unconfirmed")
        self.confirmed = True


@dataclass(slots=True, repr=False, kw_only=True)
class TeamClosure(CodexClosure):
    sweep: Sweep

    def completion_scope(self, registration: ProcessRegistration) -> EvidenceScope:
        self.sweep.require_empty(registration)
        return EvidenceScope.LEADER_GROUP_ENV_SWEEP


@dataclass(frozen=True, slots=True, repr=False)
class TeamRequest:
    prompt: str
    schema: JsonObject
    deadline: float
    stop: asyncio.Event
    confirm: Callable[[], bool]
    authorize: Callable[[], Awaitable[None]]


Exchange = Callable[[GatedProcess], Awaitable[SessionResult]]


@dataclass(slots=True, repr=False)
class IsolatedTeam(ABC):
    executable: Path
    responses: OfflineResponses
    clock: Clock
    unresolved: bool = False

    @abstractmethod
    def prepare(
        self,
        data: Path,
        peer: OfflineEndpoint,
        credential: str,
        marker: str,
        request: TeamRequest,
    ) -> tuple[ProcessLaunch, Exchange]: ...

    async def turn(
        self,
        prompt: str,
        schema: JsonObject,
        *,
        deadline: float,
        stop: asyncio.Event,
        confirm: Callable[[], bool],
        authorize: Callable[[], Awaitable[None]],
        closure: TeamClosure | None,
    ) -> SessionResult:
        if (
            self.unresolved
            or not math.isfinite(deadline)
            or stop.is_set()
            or not confirm()
        ):
            raise TeamTurnRefused()
        credential = secrets.token_urlsafe(32)
        sweep = closure.sweep if closure is not None else Sweep(new_operation_id(), {})
        async with self.responses(credential) as peer:

            def current() -> bool:
                return not peer.authenticated.is_set() and confirm()

            request = TeamRequest(prompt, schema, deadline, stop, current, authorize)
            data = Path(tempfile.mkdtemp(dir=self.executable.parent))
            try:
                for name in ("home", "tmp", "workspace"):
                    (data / name).mkdir(mode=0o700)
                launch, exchange = self.prepare(
                    data, peer, credential, sweep.marker, request
                )
                result = await self._execute(
                    data / "workspace", launch, exchange, request, closure, sweep
                )
                if not peer.authenticated.is_set():
                    raise TeamTurnRefused()
                return result
            finally:
                if not self.unresolved:
                    await joined(asyncio.to_thread(shutil.rmtree, data))

    async def _execute(
        self,
        workspace: Path,
        launch: ProcessLaunch,
        exchange: Exchange,
        request: TeamRequest,
        closure: TeamClosure | None,
        sweep: Sweep,
    ) -> SessionResult:
        remaining = request.deadline - asyncio.get_running_loop().time()
        if remaining <= 0 or request.stop.is_set() or not request.confirm():
            raise TeamTurnRefused()
        clock = SystemClock()
        cutoff = clock.monotonic_ns() + int(min(10, remaining) * 1e9)
        reader = NativeIdentityReader(clock=clock)
        await joined(
            asyncio.to_thread(reader.command_prelaunch, sweep.baseline, cutoff)
        )
        registered = None
        gate = None
        cancelled = False
        try:
            descriptor = os.open(
                workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            try:
                if closure is not None:
                    closure.request_launch()
                gate = start_gated(
                    launch,
                    new_operation_id(),
                    descriptor,
                    cutoff,
                    clock,
                    stdio_limit=FRAME_BYTES,
                )
                self.unresolved = True
            finally:
                os.close(descriptor)
            registration = await gate.prepare()
            if closure is not None:
                registered = closure
                await joined(asyncio.to_thread(closure.register, registration))
            if request.stop.is_set() or not request.confirm():
                raise TeamTurnRefused()
            await gate.acknowledge()
            return await exchange(gate)
        except TurnError as error:
            cancelled = error.reason is TurnFailure.STOP_BEFORE_START
            raise
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if gate is not None:
                await joined(
                    self._finish(gate, registered, sweep, interrupted=cancelled)
                )

    async def _finish(
        self,
        gate: GatedProcess,
        closure: TeamClosure | None,
        sweep: Sweep,
        *,
        interrupted: bool,
    ) -> None:
        try:
            await finish_gate(gate, SystemClock(), closure, interrupted=interrupted)
        finally:
            if gate.closed and not gate.gate_close_failed:
                if gate.registration is None:
                    self.unresolved = False
                elif closure is None:
                    await asyncio.to_thread(sweep.require_empty, gate.registration)
                if sweep.confirmed:
                    self.unresolved = False


class IsolatedCodex(IsolatedTeam):
    harness: Literal["codex"] = "codex"

    def prepare(
        self,
        data: Path,
        peer: OfflineEndpoint,
        credential: str,
        marker: str,
        request: TeamRequest,
    ) -> tuple[ProcessLaunch, Exchange]:
        launch = isolated_launch(self.executable, data, peer.port, credential, marker)
        home, workspace = data / "codex", data / "workspace"
        home.mkdir(mode=0o700)
        profile = CodexLaunchProfile(
            MODEL, f"http://127.0.0.1:{peer.port}/v1", "read-only"
        )
        (home / "config.toml").write_text(profile.app_server_config(workspace))

        async def exchange(gate: GatedProcess) -> SessionResult:
            rpc = AppServerRpc(
                *gate.borrow_stdio(),
                clock=asyncio.get_running_loop().time,
                next_request_id=count(1).__next__,
                max_frame_bytes=FRAME_BYTES,
                max_messages=2048,
            )
            return await team_turn(
                rpc,
                profile,
                home=home,
                workspace=workspace,
                prompt=request.prompt,
                schema=request.schema,
                deadline=request.deadline,
                stop=request.stop,
                clock=self.clock,
                confirm=request.confirm,
                authorize=request.authorize,
            )

        return launch, exchange
