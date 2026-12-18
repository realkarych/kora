import asyncio
import hashlib
import os
import threading
from collections.abc import Awaitable, Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, cast, runtime_checkable

from pydantic import ValidationError

from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.pi.bridge_protocol import BridgeRefused, BridgeReportedFailure
from kora.plugins.harness.pi.deployment import MODEL, ORIGIN, PiDeployment
from kora.plugins.harness.pi.file_call import PiFileCalls
from kora.plugins.harness.pi.installation import InstallationRefused, PiInstallation
from kora.plugins.harness.pi.shell_call import PiShellCall, ShellCallRefused
from kora.plugins.harness.pi.staged import PiHarness, PiSuiteOutcome, PiSuiteSummary
from kora.plugins.runtime.local.bound_checkout import BoundCheckout, BoundCheckoutError
from kora.plugins.runtime.local.launch import LocalLaunches
from kora.plugins.runtime.local.pi_qualification import PiQualification
from kora.plugins.runtime.local.pi_session import PiSession, PiSessionGrant
from kora.plugins.runtime.local.placements import HarnessPlacements
from kora.plugins.runtime.local.scoped_file import ScopedFile, ScopedReadError
from kora.plugins.runtime.local.scoped_shell import (
    BASH_PATH,
    ScopedShell,
    ScopedShellAdmission,
    ScopedShellError,
)
from kora.plugins.runtime.local.workspace import PathIdentity
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import thresholds
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import (
    AgentExecution,
    EventSink,
    HarnessAdapter,
    LaunchContext,
    PermissionDeniedData,
    RunnerOutcome,
    SessionResult,
    SessionSpec,
)
from kora.protocols.lifetime import ProcessRegistration, new_operation_id
from kora.protocols.policy import Policy, PolicyClient, PolicyDecision, ToolCallRequest
from kora.protocols.secret_value import SecretScope, SecretValue
from kora.protocols.vcs import WorkspaceRef
from kora.runner.agent import HostedHarness, refused
from kora.runner.calls import PolicyFailure, denial_fields
from kora.runner.channels import ChannelError
from kora.runner.installed_executable import (
    EXECUTABLE_FLAGS,
    HASH_CHUNK_BYTES,
    MAX_EXECUTABLE_BYTES,
    ExecutablePin,
    ExecutableVerificationError,
    InstalledExecutable,
    check_executable_entry,
    verify_installed_executable,
)
from kora.runner.native_io import observed
from kora.runner.peers import PeerRefused
from kora.runner.processes import ProcessError
from kora.runner.sink import RunnerSink
from kora.runner.usage import UsageLedger


@runtime_checkable
class GuardedProvider(Protocol):
    async def resolve_guarded(
        self, reference: str, ctx: ProtocolContext, current: Callable[[], bool]
    ) -> SecretValue: ...


class InstalledPi(PiHarness):
    def __init__(
        self,
        binding: "PiBinding",
        scope: SecretScope,
        context: ProtocolContext,
        policy: Policy,
        qualification: PiQualification | None,
        prepared: PathIdentity,
        placements: HarnessPlacements,
    ) -> None:
        self.prepared = prepared
        self.placements = placements
        self.shell_dirs: list[BoundCheckout] = []
        self.binding = binding
        self.ctx = context
        self.scope = scope
        self.policy = policy
        self.qualification = qualification
        self.relay: Callable[[str], Awaitable[str]] | None = (
            None if qualification is None else qualification.relay
        )
        self.clock = context.clock
        self.cutoff = (
            (1 << 63) - 1
            if context.deadline is None
            else thresholds(context.deadline, self.clock.sample()).interrupt_at_ns
        )
        self.loop = asyncio.get_running_loop()
        self.thread = threading.get_ident()
        self.lock = threading.Lock()
        self.stopped = False
        self.resources = ExitStack()
        self.session: PiSession | None = None
        self.files: ScopedFile | None = None
        self.shell: ScopedShell | None = None
        self.denials: list[PermissionDeniedData] = []
        self.turns = 0
        self.sink: RunnerSink
        self.execution: AgentExecution
        self.workspace: WorkspaceRef
        self.pending: asyncio.Task[str] | None = None
        self.settled = False
        self.finished = asyncio.Event()
        self.started = False

    def resolve(
        self, execution: AgentExecution, workspace: WorkspaceRef
    ) -> HostedHarness:
        if execution.harness != "pi" or self.ctx.attempt_id != workspace.attempt_id:
            raise refused("launch_rejected")
        self.execution = execution
        self.workspace = workspace
        return HostedHarness(cast(HarnessAdapter, self), self.kill)

    def current(self) -> bool:
        return (
            not self.stopped
            and self.clock.monotonic_ns() < self.cutoff
            and self.sink.cause() is None
            and (self.qualification is None or self.qualification.current())
        )

    def ready(self) -> bool:
        if self.session is None or not self.current():
            return False
        if threading.get_ident() != self.thread:
            return asyncio.run_coroutine_threadsafe(
                self.check_ready(), self.loop
            ).result()
        try:
            self.session.require_binding()
        except (BoundCheckoutError, BridgeRefused, InstallationRefused, ProcessError):
            return False
        return self.current()

    async def check_ready(self) -> bool:
        return self.ready()

    @contextmanager
    def guard(self) -> Generator[bool]:
        with self.lock:
            allowed = self.current()
            with self.sink.launch_guard() as active:
                yield allowed and active

    def kill(self) -> None:
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
        self.loop.call_soon_threadsafe(self.stop)

    def stop(self) -> None:
        if self.session is not None and not self.session.closed:
            self.session.stop()
        if self.files is not None:
            self.files.stop()
        if self.shell is not None:
            self.shell.stop()
        if self.pending is not None:
            self.pending.cancel()

    def progress(self, completed_turn: str | None) -> None:
        self.sink.progress()
        if completed_turn is not None:
            self.turns += 1
            self.sink.emit("turn", {"message_id": completed_turn, "truncated": False})
        if not self.current():
            raise BridgeRefused("stopped")

    def calling(self, name: str, id_: str) -> None:
        self.sink.emit(
            "tool_call", {"tool": name, "tool_use_id": id_, "output_channel": False}
        )
        if not self.current():
            raise BridgeRefused("stopped")

    def decided(
        self,
        request: ToolCallRequest,
        decision: PolicyDecision | None,
        cause: PolicyFailure | None,
    ) -> None:
        if cause is None and decision is not None:
            if decision.allow:
                return
            pattern, code = denial_fields(decision)
            source = "policy"
        else:
            cause = cause or "policy_error"
            source, pattern, code = "harness", None, cause
        denial = PermissionDeniedData.model_validate(
            {
                "tool": request.tool,
                "tool_use_id": request.tool_use_id,
                "source": source,
                "pattern": pattern,
                "code": code,
            }
        )
        if cause is not None:
            self.sink.terminate(cause)
        self.sink.emit("permission_denied", denial.model_dump(mode="json"))
        self.denials.append(denial)
        if cause is not None:
            raise BridgeRefused("stopped")

    def called(self, id_: str) -> None:
        if not any(item.tool_use_id == id_ for item in self.denials):
            self.sink.emit(
                "tool_result",
                {"tool_use_id": id_, "is_error": False, "truncated": False},
            )

    def siblings(self) -> tuple[ProcessRegistration, ...]:
        return () if self.session is None else self.session.siblings()

    async def dispatch(
        self, command: str, operation: str, cutoff: int, current: Callable[[], bool]
    ) -> str:
        if self.shell is None:
            raise ShellCallRefused()

        def active() -> bool:
            try:
                for directory in self.shell_dirs:
                    directory.verify(directory.path, cutoff, self.clock)
            except BoundCheckoutError:
                return False
            return current()

        try:
            result = await self.shell.run(
                ScopedShellAdmission(command, operation, cutoff, active)
            )
        except ScopedShellError:
            raise ShellCallRefused() from None
        text = canonical_bytes(
            {"exit_code": result.exit_code, "stdout": result.stdout}
        ).decode()
        return canonical_bytes({"text": text, "isError": False}).decode()

    def verify(self) -> tuple[PiInstallation, InstalledExecutable, ExecutablePin]:
        selection = self.binding.deployment.installation
        kit = selection.verify(self.cutoff, self.clock)
        digest = hashlib.sha256()
        descriptor = os.open(BASH_PATH, EXECUTABLE_FLAGS)
        try:
            entry = os.fstat(descriptor)
            check_executable_entry(entry)
            remaining = entry.st_size
            if not 0 < remaining <= MAX_EXECUTABLE_BYTES:
                raise InstallationRefused()
            while remaining:
                if not self.current():
                    raise BridgeRefused("stopped")
                data = os.read(descriptor, min(remaining, HASH_CHUNK_BYTES))
                if not data:
                    raise InstallationRefused()
                digest.update(data)
                remaining -= len(data)
        finally:
            os.close(descriptor)
        pin = ExecutablePin(entry.st_size, digest.hexdigest())
        executable = verify_installed_executable(
            BASH_PATH, pin, self.cutoff, self.clock
        )
        return kit, executable, pin

    async def exchange(self, spec: SessionSpec, launches: LocalLaunches) -> str:
        if (
            self.stopped
            or self.sink.cause() is not None
            or self.clock.monotonic_ns() >= self.cutoff
        ):
            raise BridgeRefused("stopped")
        deployment = self.binding.deployment
        if self.qualification is not None:
            await self.qualification.claim(
                deployment, self.cutoff, self.clock, self.kill
            )
        if not self.current():
            raise BridgeRefused("stopped")
        scan = asyncio.create_task(asyncio.to_thread(self.verify))
        if await observed(scan):
            raise asyncio.CancelledError
        kit, executable, pin = scan.result()
        if not self.current():
            raise BridgeRefused("stopped")
        checkout = BoundCheckout.capture(Path(self.workspace.root))
        self.resources.callback(checkout.close)
        if (checkout.anchor.identity, checkout.anchor.ancestors) != self.prepared:
            raise refused("launch_rejected")
        paths = launches.placements
        directories: dict[str, BoundCheckout] = {}
        for name, identity in self.placements.identities.items():
            directory = BoundCheckout.capture(paths[name])
            self.resources.callback(directory.close)
            if directory.anchor.ancestors != identity:
                raise refused("launch_rejected")
            directories[name] = directory
        home = directories["harness_home"]
        self.shell_dirs = [directories["harness_config"], directories["harness_tmp"]]
        token = launches.token
        reaper = launches.reaper
        self.files = ScopedFile(
            checkout,
            attempt=self.scope,
            session=self,
            attempt_token=token,
            secrets=self.scope,
            clock=self.clock,
            reaper=reaper,
        )
        self.shell = ScopedShell(
            checkout,
            executable,
            pin,
            home=paths["harness_config"],
            temporary=paths["harness_tmp"],
            attempt_token=token,
            secrets=self.scope,
            clock=self.clock,
            reaper=reaper,
            siblings=self.siblings,
        )
        context = replace(self.ctx, secret_admission=None, request_digest=None)
        layers = self.execution.layers()
        files = PiFileCalls(
            self.policy,
            context,
            layers,
            (),
            self.workspace,
            self.execution.node_path,
            self.files.stage_policy_file,
            report=self.decided,
        )
        shell = PiShellCall(
            self.policy,
            context,
            layers,
            (),
            self.workspace,
            self.execution.node_path,
            self.dispatch,
            self.decided,
        )
        grant = PiSessionGrant(
            checkout,
            home,
            new_operation_id(),
            self.scope,
            self.clock,
            self.cutoff,
            staged_current=self.current,
        )
        session = PiSession(
            kit,
            grant,
            reaper,
            cleanup_ns=4_000_000_000,
            term_ns=1_000_000_000,
            files=files,
            shell=shell,
            installed=self,
            log=self.ctx.logger,
        )
        self.session = session
        await session.start(ORIGIN, MODEL)
        await session.recheck_installation()
        session.require_binding()
        read = asyncio.create_task(
            self.binding.provider.resolve_guarded(
                deployment.credentials.ANTHROPIC_API_KEY, self.ctx, self.ready
            )
        )
        if await observed(read):
            raise asyncio.CancelledError
        key = read.result()
        session.require_binding()
        await session.credential(lambda: key)
        append = spec.options.get("append")
        return await session.prompt(
            spec.prompt,
            system_prompt_append=append if isinstance(append, str) else None,
        )

    async def settle(self, natural: bool) -> bool:
        end = self.clock.monotonic_ns() + 4_000_000_000
        if self.session is not None and not self.session.closed:
            try:
                await self.session.release(natural=natural)
            except (ChannelError, ProcessError, OSError):
                return False
        if self.files is not None:
            if not await self.files.settle(end):
                return False
            self.files = None
        if self.shell is not None:
            if not await self.shell.settle(end):
                return False
            self.shell = None
        self.resources.close()
        if self.qualification is not None:
            self.qualification.close()
        self.settled = True
        return True

    async def close(self) -> bool:
        if self.started:
            await self.finished.wait()
        return self.settled or await self.settle(False)

    async def run(
        self,
        spec: SessionSpec,
        policy: PolicyClient,
        sink: EventSink,
        launches: LaunchContext,
    ) -> SessionResult:
        if not isinstance(sink, RunnerSink) or not isinstance(launches, LocalLaunches):
            raise refused("launch_rejected")
        self.sink = sink
        self.started = True
        terminal = None
        status = None
        self.pending = asyncio.create_task(self.exchange(spec, launches))
        stopping = asyncio.create_task(sink.termination())
        try:
            await asyncio.wait(
                (self.pending, stopping), return_when=asyncio.FIRST_COMPLETED
            )
            if not self.pending.done():
                self.kill()
            elif not self.pending.cancelled():
                terminal = self.pending.result()
        except BridgeReportedFailure as error:
            status = error.status
            if status == 429:
                sink.emit(
                    "provider_limited",
                    {
                        "retry_after": None,
                        "scope": "rate",
                        "vendor_group": None,
                        "model": MODEL,
                        "binding": "pi",
                    },
                )
                sink.terminate("provider_limit")
            elif status in (401, 402, 403):
                sink.terminate("config_check_failed")
        except InstallationRefused:
            sink.terminate(
                "deadline"
                if self.clock.monotonic_ns() >= self.cutoff
                else "integrity_mismatch"
            )
        except (
            KoraProtocolError,
            BoundCheckoutError,
            ExecutableVerificationError,
            ScopedShellError,
            ScopedReadError,
            PeerRefused,
        ):
            sink.terminate("launch_rejected")
        except (
            BridgeRefused,
            ChannelError,
            OSError,
            ProcessError,
            ValidationError,
            UnicodeError,
        ):
            if self.clock.monotonic_ns() >= self.cutoff:
                sink.terminate("deadline")
        finally:
            stopping.cancel()
            await observed(stopping)
            if not self.pending.done():
                self.kill()
            await observed(self.pending)
            self.pending = None
            try:
                if not await self.settle(terminal is not None):
                    terminal = None
            finally:
                self.finished.set()
        ledger = UsageLedger()
        usage, coverage = ledger.rows(), ledger.coverage(False)
        if self.session is not None:
            try:
                usage, coverage = self.session.usage()
            except BridgeRefused:
                terminal = None
        if (
            terminal is not None
            and self.session is not None
            and self.session.exit_status == 0
            and sink.cause() is None
        ):
            sink.emit(
                "result",
                {"subtype": "success", "is_error": False, "terminal_reason": None},
            )
        else:
            terminal = None
        outcome = PiSuiteOutcome(
            status="failed" if terminal is None else "completed",
            terminal=terminal,
            usage=usage,
            coverage=coverage,
        )
        summary = PiSuiteSummary(
            outcome=outcome,
            denials=tuple(self.denials),
            turns=self.turns,
            status_code=status,
        )
        return self.finalise(
            summary, RunnerOutcome(sink.cause() or "completed", "none", None, None)
        )


@dataclass(frozen=True)
class PiBinding:
    deployment: PiDeployment
    provider: GuardedProvider
    adapter: type[InstalledPi] = InstalledPi
