import asyncio
import os
import socket
import stat
from collections.abc import AsyncGenerator, Coroutine
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal

from kora.ir.json import JsonObject
from kora.ir.node import ToolPolicy
from kora.observability import ProcessDiagnostics
from kora.plugins.harness.pi.bridge_protocol import BridgeReportedFailure
from kora.plugins.harness.pi.file_call import FileOperation, PiFileCalls
from kora.plugins.harness.pi.installation import PiInstallation, verify_pi_installation
from kora.plugins.harness.pi.staged import PiSuiteOutcome
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.command import COMPONENT
from kora.plugins.runtime.local.conformance_control import (
    ConformanceControl,
    PiReadProcess,
)
from kora.plugins.runtime.local.installation import RunnerRefused
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FILE,
    PI_READ_KEY,
    PI_READ_MODEL,
    PI_SUITE_ATTEMPTS,
    PI_TEXT_ATTEMPTS,
    PiReadBootstrap,
    PiReadInputs,
    PiReadObserved,
)
from kora.plugins.runtime.local.pi_session import PiSession, PiSessionGrant
from kora.plugins.runtime.local.pi_suite_exchange import (
    PAYLOAD_BYTES,
    Frame,
    PiSuiteExchange,
    PiSuiteLimit,
    encoded_outcome,
    payload_digest,
    remaining_json_text,
)
from kora.plugins.runtime.local.production import ConfiguredPolicies
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.scoped_file import ScopedFile
from kora.plugins.runtime.local.workspace_target import (
    PhysicalFileKey,
    WorkspaceTargetProof,
)
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.lifetime import ProcessRegistration
from kora.protocols.policy import (
    PolicyFileRefused,
    PolicyFileTool,
    PolicyLayers,
)
from kora.protocols.runtime import Workload
from kora.protocols.secret_value import SecretScope
from kora.protocols.time import Clock
from kora.protocols.vcs import WorkspaceRef
from kora.runner.channels import BoundedChannel, ChannelError, cancel_task
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import PeerRefused, kernel_source
from kora.runner.usage import UsageLedger


@asynccontextmanager
async def pi_feedback(inputs: PiReadInputs) -> AsyncGenerator[socket.socket]:
    path = Path(inputs.feedback)
    anchor = DirectoryAnchor.open_path(path.parent)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reporter:
            reporter.setblocking(False)
            for connecting in (True, False):
                entry = os.stat(
                    path.name, dir_fd=anchor.descriptor, follow_symlinks=False
                )
                if (
                    not stat.S_ISSOCK(entry.st_mode)
                    or path.name != inputs.feedback_identity.name
                    or PhysicalFileKey.observe(entry)
                    != PhysicalFileKey.observe(inputs.feedback_identity)
                ):
                    raise RunnerRefused("fenced")
                if connecting:
                    await asyncio.get_running_loop().sock_connect(reporter, str(path))
            peer = kernel_source(NativeIdentityReader())
            try:
                if peer.attest(reporter, None) != inputs.feedback_owner:
                    raise RunnerRefused("fenced")
            except PeerRefused:
                raise RunnerRefused("fenced") from None
            yield reporter
    finally:
        anchor.close()


PI_CLEANUP_NS: int = 4_000_000_000


async def verify_staged_pi(stage: PiReadBootstrap, clock: Clock) -> PiInstallation:
    return await asyncio.to_thread(
        verify_pi_installation,
        Path(stage.inputs.installation),
        stage.cutoff_ns,
        clock,
        expected_digest=stage.inputs.manifest,
        expected_directory=stage.inputs.identity,
        stable_placement=True,
    )


async def pi_read_session(
    state_root: Path,
    stage: PiReadBootstrap,
    workload: Workload,
    diagnostics: ProcessDiagnostics,
    control: ConformanceControl,
    reaper: AdoptedReaper,
    clock: Clock,
    exchange: PiSuiteExchange | None = None,
) -> bool:
    cutoff = stage.cutoff_ns
    installation = await verify_staged_pi(stage, clock)

    policy = ConfiguredPolicies({"allow_deny": {}}, diagnostics).configured
    if policy is None:
        raise RunnerRefused("installation_invalid")
    attempt = stage.binding.attempt_id
    log = diagnostics.logger(COMPONENT).bind(attempt_id=attempt)
    context = ProtocolContext(
        namespace_id="conformance",
        run_id=None,
        attempt_id=attempt,
        logger=log,
        secrets=None,
        secret_admission=None,
        request_digest=workload.execution_request_digest,
        deadline=None,
        clock=clock,
        activity=NoActivity(),
    )
    with ExitStack() as resources:
        checkout = BoundCheckout.capture(state_root / "checkout")
        resources.callback(checkout.close)
        placement = BoundCheckout.capture(state_root / "pi-home")
        resources.callback(placement.close)
        secrets = SecretScope(diagnostics)
        resources.callback(secrets.release)
        sdk = PiReadProcess(control, "sdk")
        read = PiReadProcess(control, "read")

        async def prepared(registration: ProcessRegistration) -> None:
            if sdk.registration is None or read.registration != registration:
                raise RunnerRefused("fenced")
            observed = PiReadObserved(sdk=sdk.registration, read=registration)
            async with (
                asyncio.timeout(
                    max(0, (cutoff - clock.monotonic_ns()) / 1_000_000_000)
                ),
                pi_feedback(stage.inputs) as reporter,
            ):
                await asyncio.get_running_loop().sock_sendall(
                    reporter, observed.model_dump_json().encode() + b"\n"
                )
                channel = BoundedChannel(reporter, clock)
                expected = b"commit:" + registration.acquisition_operation_id.encode()
                if await channel.read_frame(cutoff, len(expected)) != expected:
                    raise PolicyFileRefused()

        fixture_file = os.open(
            PI_READ_FILE,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=checkout.anchor.descriptor,
        )
        resources.callback(os.close, fixture_file)
        metadata = os.fstat(fixture_file)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != os.getuid()
        ):
            raise RunnerRefused("fenced")
        proof = WorkspaceTargetProof(
            lexical=PI_READ_FILE,
            resolved=PI_READ_FILE,
            key=PhysicalFileKey.observe(metadata),
        )
        scoped = ScopedFile(
            checkout,
            attempt=object(),
            session=object(),
            attempt_token=secrets.admit("pi-read-fixture-attempt"),
            secrets=secrets,
            clock=clock,
            reaper=reaper,
            staged_process=read,
            prepared_read=prepared,
            staged_target=proof,
        )
        accepted = False

        def admit_read(
            name: PolicyFileTool, path: str, arguments: JsonObject
        ) -> FileOperation:
            nonlocal accepted
            if (
                accepted
                or name != "read"
                or path != PI_READ_FILE
                or control.stopped.is_set()
            ):
                raise PolicyFileRefused()
            accepted = True
            return scoped.stage_policy_file(name, path, arguments)

        rules = ToolPolicy(allow=("Read",))
        if not isinstance(workload.checkout, WorkspaceRef):
            raise RunnerRefused("fenced")
        files = PiFileCalls(
            policy,
            context,
            PolicyLayers(namespace=rules, node=rules),
            (),
            workload.checkout,
            "conformance.pi",
            admit_read,
            exchange,
        )
        session = PiSession(
            installation,
            PiSessionGrant(
                checkout,
                placement,
                stage.binding.state_root_resource_id,
                secrets,
                clock,
                cutoff,
                staged_current=None if exchange is None else exchange.can_dispatch,
            ),
            reaper,
            cleanup_ns=PI_CLEANUP_NS,
            term_ns=1_000_000_000,
            log=log,
            staged_process=sdk,
            files=files,
        )

        if exchange is not None:
            return await run_pi_suite(
                session, control, stage, resources, clock, secrets, exchange, scoped
            )

        async def exercise() -> bool:
            await session.start(f"http://127.0.0.1:{stage.inputs.port}", PI_READ_MODEL)
            await session.credential(lambda: secrets.admit(PI_READ_KEY))
            terminal = await session.prompt("Read the bound fixture file.")
            return terminal == "done" and read.registration is not None

        complete, _ = await run_staged_pi(
            session, control, exercise(), resources, clock, scoped
        )
        return complete


async def run_staged_pi(
    session: PiSession,
    control: ConformanceControl,
    exercise: Coroutine[object, object, bool],
    resources: ExitStack,
    clock: Clock,
    scoped: ScopedFile | None = None,
    *,
    peer: asyncio.Task[None] | None = None,
) -> tuple[bool, int | None]:
    active = asyncio.create_task(exercise)
    stopping = peer if peer is not None else asyncio.create_task(control.stopped.wait())
    complete = False
    try:
        await asyncio.wait((active, stopping), return_when=asyncio.FIRST_COMPLETED)
        if active.done() and not stopping.done() and not control.stopped.is_set():
            complete = active.result()
    finally:
        if not complete:
            session.stop()
        if scoped is not None:
            scoped.stop()
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)
        if peer is None:
            await cancel_task(stopping)
        try:
            settled = scoped is None or await scoped.settle(
                clock.monotonic_ns() + PI_CLEANUP_NS
            )
        finally:
            if scoped is not None and scoped.occupied:
                resources.pop_all()
            try:
                status = await session.release(natural=complete)
            finally:
                if not session.closed:
                    resources.pop_all()
        if (
            not settled
            or not session.closed
            or (peer is None and complete and status != 0)
        ):
            raise RunnerRefused("ownership")
    return complete, status


async def run_pi_suite(
    session: PiSession,
    control: ConformanceControl,
    stage: PiReadBootstrap,
    resources: ExitStack,
    clock: Clock,
    secrets: SecretScope,
    exchange: PiSuiteExchange,
    scoped: ScopedFile | None = None,
) -> bool:
    terminal: str | None = None
    status: Literal["completed", "failed", "max_events"] | None = None

    async def exercise() -> bool:
        nonlocal terminal, status
        await session.start(f"http://127.0.0.1:{stage.inputs.port}", PI_READ_MODEL)
        await session.credential(lambda: secrets.admit(PI_READ_KEY))
        inputs = await exchange.inputs()
        attempt = stage.binding.attempt_id
        if (inputs.append is not None) != (attempt == PI_SUITE_ATTEMPTS[2]) or (
            inputs.max_events == 3
        ) != (attempt == PI_SUITE_ATTEMPTS[5]):
            raise RunnerRefused("fenced")
        try:
            terminal = await session.prompt(
                inputs.prompt, system_prompt_append=inputs.append
            )
        except PiSuiteLimit:
            status = "max_events"
            return False
        except BridgeReportedFailure as error:
            if error.code != "prompt":
                raise
            status = "failed"
        else:
            try:
                remaining_json_text(terminal, PAYLOAD_BYTES)
            except ChannelError:
                terminal = None
                return False
            status = "completed"
        return True

    watching = asyncio.create_task(exchange.watch())
    try:
        _, code = await run_staged_pi(
            session,
            control,
            exercise(),
            resources,
            clock,
            scoped,
            peer=watching,
        )
        if control.stopped.is_set() or exchange.lost.is_set() or status is None:
            return False
        expected = {"completed": 0, "failed": 1}
        if code is None or expected.get(status, code) != code:
            raise RunnerRefused("ownership")
        usage, coverage = (
            session.usage() if scoped is None else ((), UsageLedger().coverage(False))
        )
        outcome = PiSuiteOutcome(
            status=status, terminal=terminal, usage=usage, coverage=coverage
        )
        try:
            payload = encoded_outcome(outcome)
            expected_receipt = payload_digest(payload).encode()
            confirmation = exchange.ask(Frame.OUTCOME, payload, Frame.DIGEST)
            del outcome, terminal, usage, coverage, payload
            return await confirmation == expected_receipt
        except (ChannelError, RunnerRefused):
            return False
    finally:
        await cancel_task(watching)


async def pi_text_session(
    state_root: Path,
    stage: PiReadBootstrap,
    diagnostics: ProcessDiagnostics,
    control: ConformanceControl,
    reaper: AdoptedReaper,
    clock: Clock,
    exchange: PiSuiteExchange | None = None,
) -> bool:
    installation = await verify_staged_pi(stage, clock)
    attempt = stage.binding.attempt_id
    if exchange is None and attempt not in PI_TEXT_ATTEMPTS:
        raise RunnerRefused("fenced")
    with ExitStack() as resources:
        checkout = BoundCheckout.capture(state_root / "checkout")
        resources.callback(checkout.close)
        placement = BoundCheckout.capture(state_root / "pi-home")
        resources.callback(placement.close)
        secrets = SecretScope(diagnostics)
        resources.callback(secrets.release)
        sdk = PiReadProcess(control, "sdk")
        session = PiSession(
            installation,
            PiSessionGrant(
                checkout,
                placement,
                stage.binding.state_root_resource_id,
                secrets,
                clock,
                stage.cutoff_ns,
                staged_current=None if exchange is None else exchange.can_dispatch,
            ),
            reaper,
            cleanup_ns=PI_CLEANUP_NS,
            term_ns=1_000_000_000,
            log=diagnostics.logger(COMPONENT).bind(attempt_id=attempt),
            staged_process=sdk,
        )

        if exchange is not None:
            return await run_pi_suite(
                session, control, stage, resources, clock, secrets, exchange
            )

        async def exercise() -> bool:
            await session.start(f"http://127.0.0.1:{stage.inputs.port}", PI_READ_MODEL)
            await session.credential(lambda: secrets.admit(PI_READ_KEY))
            return await session.prompt(attempt) == "done"

        complete, _ = await run_staged_pi(
            session, control, exercise(), resources, clock
        )
        if complete and sdk.registration is None:
            raise RunnerRefused("ownership")
        return complete


async def report_pi_read_complete(
    stage: PiReadBootstrap, clock: Clock, *, wait_for_exit: bool = False
) -> None:
    async with (
        asyncio.timeout(
            max(0, (stage.cutoff_ns - clock.monotonic_ns()) / 1_000_000_000)
        ),
        pi_feedback(stage.inputs) as reporter,
    ):
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(reporter, b"complete\n")
        if wait_for_exit and await loop.sock_recv(reporter, 1) != b"a":
            raise RunnerRefused("ownership")
