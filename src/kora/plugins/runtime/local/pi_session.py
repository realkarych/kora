import asyncio
import os
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, TypeVar

from kora.ir.cost import UsageCoverage, UsageRow
from kora.observability import CATALOG, ComponentLogger, EventSpec, FieldKind, Level
from kora.plugins.harness.pi.bridge_protocol import (
    MAX_FRAME_BYTES,
    BridgeChannel,
    BridgeRefused,
    InstalledControl,
)
from kora.plugins.harness.pi.file_call import PiFileCalls
from kora.plugins.harness.pi.installation import InstallationRefused, PiInstallation
from kora.plugins.harness.pi.shell_call import PiShellCall
from kora.plugins.runtime.local.bound_checkout import (
    BoundCheckout,
    BoundCheckoutError,
    CheckoutFailure,
)
from kora.plugins.runtime.local.command import COMPONENT
from kora.plugins.runtime.local.conformance_control import PiReadProcess
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.protocols.lifetime import (
    EnvironmentVariable,
    OperationId,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    ProcessRegistration,
    ResourceId,
    new_operation_id,
)
from kora.protocols.secret_value import SecretScope, SecretValue
from kora.protocols.time import Clock
from kora.runner.channels import ChannelError, ChannelFailure, cancel_task
from kora.runner.child_wait import (
    ChildWatch,
    DirectChildProbe,
    Readiness,
    native_direct_child_wait,
)
from kora.runner.filesystem import FilesystemError, verify_private
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.runner.native_io import observed
from kora.runner.process_stdio import StdioStreams
from kora.runner.processes import (
    GatedProcess,
    ProcessCondition,
    ProcessError,
    start_gated,
)

Settlement = TypeVar("Settlement")

PI_SESSION: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.pi_session",
        COMPONENT,
        Level.DEBUG,
        "the attempt runner observed a Pi session lifecycle outcome",
        {"outcome": FieldKind.STRING},
    )
)


@dataclass(frozen=True, repr=False)
class PiSessionBinding:
    checkout: BoundCheckout
    placement: BoundCheckout
    directory_id: ResourceId
    scope: SecretScope
    clock: Clock
    cutoff_ns: int


class PiSessionGrant:
    def __init__(
        self,
        checkout: BoundCheckout,
        placement: BoundCheckout,
        directory_id: ResourceId,
        scope: SecretScope,
        clock: Clock,
        cutoff_ns: int,
        *,
        staged_current: Callable[[], bool] | None = None,
    ) -> None:
        self.binding: Final = PiSessionBinding(
            checkout, placement, directory_id, scope, clock, cutoff_ns
        )
        self._loop = asyncio.get_running_loop()
        self._holder: object | None = None
        self._revoked = False
        self._staged_current = staged_current

    def require_current(self) -> None:
        if (
            asyncio.get_running_loop() is not self._loop
            or self._revoked
            or self.binding.scope.released
            or (self._staged_current is not None and not self._staged_current())
        ):
            raise BridgeRefused("stopped")
        if self.binding.clock.monotonic_ns() >= self.binding.cutoff_ns:
            raise BridgeRefused("deadline")

    def claim(self, holder: object) -> None:
        self.require_current()
        if self._holder is not None:
            raise BridgeRefused("protocol")
        self._holder = holder

    def revoke(self, holder: object) -> None:
        if asyncio.get_running_loop() is self._loop and (
            self._holder is None or self._holder is holder
        ):
            self._revoked = True


class PiSession:
    def __init__(
        self,
        installation: PiInstallation,
        grant: PiSessionGrant,
        reaper: AdoptedReaper,
        *,
        cleanup_ns: int,
        term_ns: int,
        log: ComponentLogger | None = None,
        staged_process: PiReadProcess | None = None,
        files: PiFileCalls | None = None,
        shell: PiShellCall | None = None,
        installed: InstalledControl | None = None,
    ) -> None:
        self._require_ordinary_installation(installation)
        if cleanup_ns <= 0 or not 0 < term_ns <= cleanup_ns:
            raise ValueError("invalid Pi cleanup bounds")
        self._loop = asyncio.get_running_loop()
        self._installation = installation
        self._grant = grant
        self._grant_holder = object()
        self._checkout = grant.binding.checkout
        self._placement = grant.binding.placement
        self._clock = grant.binding.clock
        self._cutoff_ns = grant.binding.cutoff_ns
        self._cleanup_ns = cleanup_ns
        self._term_ns = term_ns
        self._reaper = reaper
        self._log = log
        self._staged_process = staged_process
        self._files = files
        self._shell = shell
        self._installed = installed
        self._identities = NativeIdentityReader(clock=self._clock)
        self._child_probe, self._watch_child = native_direct_child_wait()
        self._nonce: OperationId = new_operation_id()
        self._gate: GatedProcess | None = None
        self._streams: StdioStreams | None = None
        self._channel: BridgeChannel | None = None
        self._installation_scan: asyncio.Task[None] | None = None
        self._release_task: asyncio.Task[int | None] | None = None
        self._release_attempted = False
        self._forced: asyncio.Future[int] = self._loop.create_future()
        self._prepared = False
        self._activation_started = False
        self._stopped = False
        self._closed = False

    def _require_ordinary_installation(self, installation: PiInstallation) -> None:
        if installation.witness_digest is not None:
            raise InstallationRefused()

    @property
    def closed(self) -> bool:
        return self._closed

    def _emit(self, level: Level, outcome: str) -> None:
        if self._log is not None:
            self._log.emit_at(level, PI_SESSION, outcome=outcome)

    def _require_current(self) -> None:
        if (
            asyncio.get_running_loop() is not self._loop
            or self._stopped
            or (self._staged_process is not None and not self._staged_process.current())
            or self._release_task is not None
        ):
            raise BridgeRefused("stopped")
        self._grant.require_current()

    def _require_placement(self) -> None:
        self._require_current()
        self._checkout.verify(self._checkout.path, self._cutoff_ns, self._clock)
        self._placement.verify(self._placement.path, self._cutoff_ns, self._clock)
        try:
            verify_private(self._placement.anchor.descriptor, directory=True)
        except (OSError, FilesystemError):
            raise BoundCheckoutError(CheckoutFailure.UNAVAILABLE) from None
        root = self._installation.root
        checkout = self._checkout.path
        home = self._placement.path
        if any(
            left.is_relative_to(right) or right.is_relative_to(left)
            for left, right in ((checkout, home), (checkout, root), (home, root))
        ):
            raise InstallationRefused()

    def _launch_recipe(self) -> ProcessLaunch:
        node = str(self._installation.node)
        home = str(self._placement.path)
        return ProcessLaunch(
            executable=node,
            argv=(node, "--no-global-search-paths", str(self._installation.bridge)),
            environment=(
                EnvironmentVariable(name="HOME", value=home),
                EnvironmentVariable(name="TMPDIR", value=home),
                EnvironmentVariable(name="PI_OFFLINE", value="1"),
            ),
            working_directory_resource_id=self._grant.binding.directory_id,
            stdin=None,
            stdout=None,
            stderr=ProcessOutput.CAPTURE,
            domain=ProcessDomain.DETACHED,
        )

    def _process(self) -> GatedProcess:
        if self._gate is None:
            raise BridgeRefused("stopped")
        return self._gate

    async def _prepare(self) -> ProcessRegistration:
        self._require_current()
        self._grant.claim(self._grant_holder)
        try:
            self._require_placement()
            await self.recheck_installation()
            self._require_placement()
            if self._staged_process is not None:
                await self._staged_process.before_spawn(self._nonce, self._cutoff_ns)
                self._require_placement()
            self._gate = start_gated(
                self._launch_recipe(),
                self._nonce,
                self._checkout.anchor.descriptor,
                self._cutoff_ns,
                self._clock,
                self._identities,
                stdio_limit=MAX_FRAME_BYTES - 1,
                wait_owner=self._reaper,
            )
            registration = await self._gate.prepare()
            self._require_current()
            self._prepared = True
            return registration
        finally:
            if not self._prepared:
                self.stop()

    async def _before_activation(self) -> None:
        await self.recheck_installation()

    async def _connect(self) -> BridgeChannel:
        registration = await self._prepare()
        try:
            await self._before_activation()
            if self._staged_process is not None:
                await self._staged_process.before_activation(
                    registration, self._cutoff_ns
                )
            self._require_placement()
            gate = self._process()
            self._activation_started = True
            await gate.acknowledge()
            self._require_current()
            self._streams = gate.borrow_stdio()
            self._channel = self._new_channel(self._streams)
            self._emit(Level.DEBUG, "activated")
            return self._channel
        finally:
            if self._channel is None:
                self.stop()

    async def start(self, origin: str, model: str) -> None:
        channel = await self._connect()
        await channel.initialize(origin, model)

    def _new_channel(self, streams: StdioStreams) -> BridgeChannel:
        return BridgeChannel(
            streams,
            self._nonce,
            self._cutoff_ns,
            self._clock,
            self.require_binding,
            self.recheck_installation,
            self.require_final_binding,
            files=self._files,
            shell=self._shell,
            installed=self._installed,
            on_revoked=self._bridge_closed,
            usage_exit=self._usage_exit,
        )

    def _bridge_closed(self) -> None:
        if not self._stopped:
            self._fence()
            self._begin_release()

    @property
    def exit_status(self) -> int | None:
        return self._usage_exit()

    def _usage_exit(self) -> int | None:
        return self._process().returncode if self._closed else None

    def siblings(self) -> tuple[ProcessRegistration, ...]:
        original = None if self._gate is None else self._gate.registration
        return () if original is None else (original,)

    def _binding_registration(self) -> ProcessRegistration:
        self._require_placement()
        self._process().require_acquired()
        registration = self._process().registration
        if registration is None:
            raise BridgeRefused("stopped")
        return registration

    def _matches_binding(
        self, registration: ProcessRegistration, *, allow_exit: bool
    ) -> bool:
        observation = self._identities.read(registration.process.pid)
        process = observation.process
        if (
            process is not None
            and process.identity == registration.process
            and process.process_group_id == registration.process_group_id
            and process.session_id == registration.session_id
            and process.parent_pid == os.getpid()
            and (allow_exit or not process.dead)
        ):
            return True
        if observation.state is IdentityState.ABSENT and allow_exit:
            return False
        raise BridgeRefused("stopped")

    def require_binding(self, allow_exit: bool = False) -> None:
        registration = self._binding_registration()
        probe = self._child_probe
        if self._matches_binding(registration, allow_exit=allow_exit):
            return
        if probe is None or probe.read(registration) is not Readiness.READY:
            raise BridgeRefused("stopped")

    def _require_current_receipt(self, revoked: asyncio.Future[None]) -> None:
        if revoked.done():
            raise BridgeRefused("closed")
        if self._stopped:
            raise BridgeRefused("stopped")
        if self._clock.monotonic_ns() >= self._cutoff_ns:
            raise BridgeRefused("deadline")

    def _receipt_registration(
        self, revoked: asyncio.Future[None]
    ) -> ProcessRegistration:
        self._require_current_receipt(revoked)
        try:
            return self._binding_registration()
        except BoundCheckoutError as error:
            if error.reason is not CheckoutFailure.DEADLINE:
                raise
            raise BridgeRefused("deadline") from None

    async def require_final_binding(self, revoked: asyncio.Future[None]) -> None:
        registration = self._receipt_registration(revoked)
        if self._matches_binding(registration, allow_exit=True):
            return

        probe, watch_child = self._child_probe, self._watch_child
        if probe is None or watch_child is None:
            raise BridgeRefused("stopped")
        readiness = probe.read(registration)
        if readiness is Readiness.READY:
            return
        if readiness is Readiness.MISMATCH:
            raise BridgeRefused("stopped")
        await self.wait_for_final_binding(registration, revoked, probe, watch_child)

    async def wait_for_receipt_exit(self, revoked: asyncio.Future[None]) -> None:
        self._require_current_receipt(revoked)
        exit_observed = asyncio.create_task(self._process().wait_exit(self._cutoff_ns))
        try:
            await asyncio.wait(
                (exit_observed, revoked), return_when=asyncio.FIRST_COMPLETED
            )
            self._require_current_receipt(revoked)
            exit_observed.result()
        except ChannelError as error:
            if error.reason is not ChannelFailure.DEADLINE:
                raise
            raise BridgeRefused("deadline") from None
        finally:
            if not exit_observed.done():
                await cancel_task(exit_observed)
            elif not exit_observed.cancelled():
                exit_observed.exception()

    async def wait_for_final_binding(
        self,
        registration: ProcessRegistration,
        revoked: asyncio.Future[None],
        probe: DirectChildProbe,
        watch_child: Callable[[int], ChildWatch],
    ) -> None:
        exit_observed = False
        while True:
            self._require_current_receipt(revoked)
            watch = watch_child(registration.process.pid)
            try:
                if not exit_observed:
                    await self.wait_for_receipt_exit(revoked)
                    exit_observed = True
                if self._receipt_registration(revoked) != registration:
                    raise BridgeRefused("stopped")
                if self._matches_binding(registration, allow_exit=True):
                    return
                readiness = probe.read(registration)
                if readiness is Readiness.READY:
                    return
                if readiness is Readiness.MISMATCH:
                    raise BridgeRefused("stopped")
                await asyncio.wait(
                    (watch.changed, revoked), return_when=asyncio.FIRST_COMPLETED
                )
                self._require_current_receipt(revoked)
                watch.changed.result()
            finally:
                watch.close()

    def _scan_installation(self) -> None:
        self._installation.recheck(self._cutoff_ns, self._clock)

    async def recheck_installation(self) -> None:
        self._require_current()
        if self._installation_scan is not None:
            raise BridgeRefused("protocol")
        scan = asyncio.create_task(asyncio.to_thread(self._scan_installation))
        self._installation_scan = scan
        try:
            await asyncio.shield(scan)
            self._require_current()
        except asyncio.CancelledError:
            self.stop()
            raise
        finally:
            if scan.done() and self._installation_scan is scan:
                self._installation_scan = None

    def _require_channel(self) -> BridgeChannel:
        if self._channel is None:
            raise BridgeRefused("stopped")
        return self._channel

    async def _checked_channel(self) -> BridgeChannel:
        if asyncio.get_running_loop() is not self._loop:
            raise BridgeRefused("stopped")
        channel = self._require_channel()
        try:
            self.require_binding()
            await self.recheck_installation()
            self.require_binding()
        except (BoundCheckoutError, InstallationRefused, ProcessError):
            channel.revoke()
            raise
        except BridgeRefused as error:
            if error.code in ("deadline", "stopped"):
                channel.revoke()
            raise
        return channel

    async def credential(self, admit: Callable[[], SecretValue]) -> None:
        channel = await self._checked_channel()

        def scoped_key() -> SecretValue:
            key = admit()
            self._require_current()
            if not key.belongs_to(self._grant.binding.scope):
                raise BridgeRefused("protocol")
            return key

        await channel.credential(scoped_key)

    async def prompt(
        self, text: str, *, system_prompt_append: str | None = None
    ) -> str:
        channel = await self._checked_channel()
        return await channel.prompt(text, system_prompt_append=system_prompt_append)

    def usage(self) -> tuple[tuple[UsageRow, ...], UsageCoverage]:
        return self._require_channel().usage_snapshot()

    def _fence(self) -> None:
        self._stopped = True
        self._grant.revoke(self._grant_holder)
        if self._gate is not None:
            try:
                self._gate.close_gate()
            except OSError:
                self._emit(Level.WARNING, "gate_close_failed")

    def stop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise BridgeRefused("stopped")
        if not self._forced.done():
            self._forced.set_result(self._clock.monotonic_ns())
            self._fence()
            if self._channel is not None:
                self._channel.revoke()
        self._begin_release()

    def _begin_release(self) -> asyncio.Task[int | None]:
        if self._release_task is None:
            retry = self._release_attempted
            self._release_attempted = True
            self._release_task = asyncio.create_task(self._settle_release(retry=retry))
            self._release_task.add_done_callback(self._record_release)
        return self._release_task

    def _record_release(self, task: asyncio.Task[int | None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._emit(Level.WARNING, "closure_unconfirmed")
        elif self._closed:
            self._emit(Level.DEBUG, "released")

    async def release(self, *, natural: bool) -> int | None:
        if asyncio.get_running_loop() is not self._loop:
            raise BridgeRefused("stopped")
        if not natural or self._installation_scan is not None:
            self.stop()
        release = self._begin_release()
        cancelled = await observed(release)
        if self._release_task is release and not self._closed:
            self._release_task = None
        if cancelled:
            raise asyncio.CancelledError
        return release.result()

    async def _settle_natural(self, owner: GatedProcess, cutoff_ns: int) -> bool:
        if self._forced.done():
            return False
        settled = asyncio.create_task(owner.settle(cutoff_ns))
        try:
            await asyncio.wait(
                (settled, self._forced), return_when=asyncio.FIRST_COMPLETED
            )
            if self._forced.done():
                return False
            settled.result()
            return True
        except ChannelError as error:
            if error.reason is not ChannelFailure.DEADLINE:
                raise
            return False
        finally:
            if not settled.done():
                await cancel_task(settled)
            elif not settled.cancelled():
                settled.exception()

    async def _settle_forced(
        self,
        owner: GatedProcess,
        cutoff_ns: int,
        settle: Callable[[int], Awaitable[Settlement]],
    ) -> Settlement:
        now = self._clock.monotonic_ns()
        if now < cutoff_ns:
            owner.signal(signal.SIGTERM, cutoff_ns)
            term_cutoff = now + min(self._term_ns, (cutoff_ns - now) // 2)
            try:
                return await settle(term_cutoff)
            except ChannelError as error:
                if error.reason is not ChannelFailure.DEADLINE:
                    raise
        kill_cutoff = max(cutoff_ns, self._clock.monotonic_ns() + self._term_ns)
        owner.signal(signal.SIGKILL, kill_cutoff)
        return await settle(cutoff_ns)

    async def _settle_release(self, *, retry: bool) -> int | None:
        owner = self._gate
        settling_ns = self._clock.monotonic_ns()
        cutoff_ns = settling_ns + self._cleanup_ns
        self._fence()
        result = None
        try:
            if owner is not None and self._activation_started:
                grace_ns = min(self._term_ns, self._cleanup_ns // 3)
                if retry:
                    await owner.settle(cutoff_ns)
                elif not await self._settle_natural(owner, settling_ns + grace_ns):
                    if self._forced.done():
                        cutoff_ns = self._forced.result() + self._cleanup_ns
                    await self._settle_forced(owner, cutoff_ns, owner.settle)
                await owner.drain(cutoff_ns)
            elif owner is not None:
                if not retry and self._forced.done() and owner.registration is not None:
                    cutoff_ns = self._forced.result() + self._cleanup_ns
                    result = await self._settle_forced(
                        owner, cutoff_ns, owner.release_unactivated
                    )
                else:
                    result = await owner.release_unactivated(cutoff_ns)
        finally:
            scan = self._installation_scan
            if scan is not None:
                await observed(scan)
                self._installation_scan = None
        if owner is not None:
            if self._activation_started:
                result = owner.release(self._clock.monotonic_ns() + self._cleanup_ns)
            if owner.gate_close_failed or not owner.closed:
                raise ProcessError(ProcessCondition.UNKNOWN)
        self._closed = True
        return result
