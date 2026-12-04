import asyncio
import os
import signal
import sys
from asyncio import Future
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TypeVar

from pydantic import ValidationError

from kora.ir.json import JsonObject, JsonValue
from kora.observability import (
    CATALOG,
    EventSpec,
    FieldKind,
    Level,
    SecretAdmissionError,
    current_diagnostics,
)
from kora.plugins.runtime.local.bound_checkout import (
    BoundCheckout,
    BoundCheckoutError,
    CheckoutFailure,
)
from kora.plugins.runtime.local.command import COMPONENT
from kora.plugins.runtime.local.command_stop import GRACE_NS
from kora.plugins.runtime.local.conformance_control import PiReadProcess
from kora.plugins.runtime.local.environment import candidate_environment
from kora.plugins.runtime.local.file_role_protocol import (
    MAX_CUTOFF,
    READ_BYTES,
    ROLE_MODULE,
    Commit,
    Correlation,
    Done,
    EditAction,
    EditRefused,
    FileAction,
    Frame,
    MutationAction,
    MutationSize,
    MutationTerminal,
    Prepare,
    Prepared,
    ReadAction,
    ReadSize,
    Refused,
    RoleReady,
    WriteAction,
    digest,
    receive,
    record_bytes,
    send,
)
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.workspace_target import (
    AbsentMutationProof,
    ExistingMutationProof,
    MutationTargetProof,
    PhysicalFileKey,
    WorkspaceTargetError,
    WorkspaceTargetProof,
    checkout_root_proof,
    validate_workspace_path,
)
from kora.protocols.common import FileStopBinding, PolicyFileEvidence
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    ProcessRegistration,
    new_operation_id,
)
from kora.protocols.policy import PolicyFileRefused, PolicyFileTool
from kora.protocols.secret_value import SecretRevealRefused, SecretScope, SecretValue
from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    wait_future,
)
from kora.runner.identity import SCAN_NS, IdentityReader
from kora.runner.native_io import NativeExecutor, NativeIOUnresolved, observed
from kora.runner.processes import (
    GatedProcess,
    ProcessCondition,
    ProcessError,
    SignalResult,
    mapped_deadline_ns,
    start_gated,
)

Result = TypeVar("Result")
SCOPED_FILE = CATALOG.register(
    EventSpec(
        "runtime.local.scoped_file",
        COMPONENT,
        Level.INFO,
        "the attempt runner handled a scoped file operation",
        {
            "outcome": FieldKind.STRING,
            "issued": FieldKind.BOOLEAN,
            "released": FieldKind.BOOLEAN,
            "effect": FieldKind.STRING,
        },
    )
)


class ReadFailure(StrEnum):
    BUSY = "busy"
    REJECTED = "rejected"
    STOPPED = "stopped"
    EXPIRED = "expired"
    REFUSED = "refused"
    LOST = "lost"
    UNRESOLVED = "unresolved"


class ScopedReadError(Exception):
    def __init__(self, reason: ReadFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


class ReadProof(StrEnum):
    INDEPENDENT = "independent"


@dataclass(frozen=True, repr=False, slots=True, eq=False)
class NativeFileCall:
    credential_fields: tuple[str, ...] = ()
    _claimed: bool = field(default=False, init=False)

    def claim(self) -> None:
        if self._claimed:
            raise ScopedReadError(ReadFailure.REJECTED)
        object.__setattr__(self, "_claimed", True)


NativeReadCall = NativeFileCall


@dataclass(frozen=True, repr=False, slots=True, eq=False)
class ReadCall:
    attempt: object
    session: object
    native_call: NativeReadCall
    action: ReadAction
    cutoff_ns: int
    current: Callable[[], bool]


@dataclass(frozen=True, repr=False, slots=True)
class ReadAdmission:
    call: ReadCall
    proof: ReadProof | WorkspaceTargetProof


@dataclass(frozen=True, repr=False, slots=True)
class PreparedRead:
    handle: object
    target: WorkspaceTargetProof


class MutationAuthority:
    def __init__(self, current: Callable[[], bool] | None = None) -> None:
        self._current = current
        self._bound = False
        self._revoked = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._fence: Callable[[], None] | None = None

    @property
    def current(self) -> bool:
        return not self._revoked and (self._current is None or self._current())

    def bind(self, fence: Callable[[], None]) -> Callable[[], None]:
        if self._bound or self._revoked:
            raise ScopedReadError(ReadFailure.REJECTED)
        self._loop = asyncio.get_running_loop()
        self._bound = True
        self._fence = fence
        return self._unbind

    def _unbind(self) -> None:
        self._fence = None
        self._loop = None

    def revoke(self) -> None:
        fence = self._fence
        if fence is not None and asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("mutation authority belongs to the runner event loop")
        self._revoked = True
        self._unbind()
        if fence is not None:
            fence()


@dataclass(frozen=True, repr=False, slots=True, eq=False)
class MutationCall:
    attempt: object
    session: object
    native_call: NativeFileCall
    action: MutationAction
    cutoff_ns: int
    authority: MutationAuthority


@dataclass(frozen=True, repr=False, slots=True)
class MutationAdmission:
    call: MutationCall
    proof: ReadProof | MutationTargetProof | None


class MutationEffect(StrEnum):
    UNISSUED = "unissued"
    UNKNOWN = "unknown"
    REFUSED = "refused"
    APPLIED = "applied"


@dataclass(frozen=True, repr=False, slots=True)
class MutationObservation:
    issued: bool
    effect: MutationEffect
    size: int | None
    released: bool
    delivered: bool
    failure: ReadFailure | None


@dataclass(frozen=True, repr=False, slots=True, eq=False)
class MutationHandle:
    observe: Callable[[], MutationObservation]


@dataclass(repr=False, slots=True)
class _MutationState:
    issued: bool = False
    released: bool = False
    delivered: bool = False
    receipt: MutationTerminal | None = None
    failure: ReadFailure | None = None

    def observe(self) -> MutationObservation:
        receipt = self.receipt
        if isinstance(receipt, MutationSize):
            effect = MutationEffect.APPLIED
        elif receipt is not None:
            effect = MutationEffect.REFUSED
        else:
            effect = MutationEffect.UNKNOWN if self.issued else MutationEffect.UNISSUED
        return MutationObservation(
            self.issued,
            effect,
            receipt.size if isinstance(receipt, MutationSize) else None,
            self.released,
            self.delivered,
            self.failure,
        )


@dataclass(frozen=True, repr=False, slots=True)
class PreparedMutation:
    handle: MutationHandle
    target: MutationTargetProof


class OwnedFile:
    def __init__(
        self,
        call: ReadCall | MutationCall,
        generation: int,
        observe_failure: Callable[["OwnedFile"], None],
    ) -> None:
        loop = asyncio.get_running_loop()
        self.call = call
        self.correlation = Correlation(
            operation=new_operation_id(),
            generation=generation,
            nonce=new_operation_id(),
        )
        self.mutation = _MutationState() if isinstance(call, MutationCall) else None
        self.handle = (
            object() if self.mutation is None else MutationHandle(self.mutation.observe)
        )
        self.stopped = asyncio.Event()
        self.ready: Future[None] = loop.create_future()
        self.prepared: Future[tuple[PreparedRead | PreparedMutation, str] | None] = (
            loop.create_future()
        )
        self.admitted: Future[str] = loop.create_future()
        self.commit: Commit | None = None
        self.issued = False
        self.failure: ReadFailure | None = None
        self.gate: GatedProcess | None = None
        self.activating = False
        self.completing = False
        self.handoff = False
        self.native_unresolved = False
        self.waiter: asyncio.Task[object] | None = None
        self.cancellations = 0
        self.task: asyncio.Task[str | MutationTerminal | None] | None = None
        self.retry: asyncio.Task[bool] | None = None
        self._unbind_authority = (
            call.authority.bind(lambda: observe_failure(self))
            if isinstance(call, MutationCall)
            else None
        )

    def current(self) -> bool:
        if isinstance(self.call, MutationCall):
            return self.call.authority.current
        return self.call.current()

    def mark_released(self) -> None:
        if self.mutation is not None:
            self.mutation.released = True
        if self._unbind_authority is not None:
            self._unbind_authority()

    def stop(self, failure: ReadFailure) -> None:
        if self.failure is None:
            self.failure = failure
            if self.mutation is not None:
                self.mutation.failure = failure
            self.stopped.set()
            if self.gate is not None:
                try:
                    self.gate.close_gate()
                except OSError:
                    return

    def mark_issued(self) -> None:
        self.issued = True
        if self.mutation is not None:
            self.mutation.issued = True

    def first_terminal_byte(self) -> None:
        if not self.issued:
            raise ChannelError(ChannelFailure.MALFORMED)


def file_strings(value: JsonValue) -> Generator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for field in value.values():
            yield from file_strings(field)
    elif isinstance(value, list):
        for element in value:
            yield from file_strings(element)


def checked_mutation_proof(
    evidence: PolicyFileEvidence,
) -> ReadProof | MutationTargetProof:
    if evidence == "by_name":
        return ReadProof.INDEPENDENT
    device, inode, owner = evidence.key
    key = PhysicalFileKey(device=device, inode=inode, owner_uid=owner)
    if evidence.absent_leaf is None:
        return ExistingMutationProof(
            lexical=evidence.lexical, resolved=evidence.resolved, key=key
        )
    return AbsentMutationProof(
        lexical=evidence.lexical,
        resolved=evidence.resolved,
        parent=key,
        leaf=evidence.absent_leaf,
    )


class ScopedFile:
    def __init__(
        self,
        checkout: BoundCheckout,
        *,
        attempt: object,
        session: object,
        attempt_token: SecretValue,
        secrets: SecretScope,
        clock: Clock,
        reaper: AdoptedReaper,
        identities: IdentityReader | None = None,
        staged_process: PiReadProcess | None = None,
        prepared_read: Callable[[ProcessRegistration], Awaitable[None]] | None = None,
        staged_target: WorkspaceTargetProof | None = None,
    ) -> None:
        if not attempt_token.belongs_to(secrets):
            raise ScopedReadError(ReadFailure.REJECTED)
        self._checkout = checkout
        self._attempt = attempt
        self._session = session
        self._attempt_token = attempt_token
        self._secrets = secrets
        self._clock = clock
        self._reaper = reaper
        self._identities = identities
        self._staged_process = staged_process
        self._prepared_read = prepared_read
        self._staged_target = staged_target
        self._generation = 0
        self._active: OwnedFile | None = None
        diagnostics = current_diagnostics()
        self._log = diagnostics.logger(COMPONENT) if diagnostics is not None else None

    @property
    def occupied(self) -> bool:
        return self._active is not None

    def stop(self) -> None:
        if self._active is not None:
            self._active.stop(ReadFailure.STOPPED)

    def stage_policy_file(
        self, name: PolicyFileTool, path: str, arguments: JsonObject
    ) -> Callable[
        [PolicyFileEvidence, int, Callable[[], bool], FileStopBinding | None],
        Awaitable[str],
    ]:
        fields = {**arguments, "path": path}
        try:
            validate_workspace_path(path, str(self._checkout.path))
            action: FileAction = {
                "read": ReadAction,
                "edit": EditAction,
                "write": WriteAction,
            }[name].model_validate(fields)
            if "kind" in fields:
                raise PolicyFileRefused()
            values = set(file_strings(arguments))
            if isinstance(action, WriteAction):
                values.add(action.content)
            elif isinstance(action, EditAction):
                values.update(
                    text
                    for edit in action.edits
                    for text in (edit.oldText, edit.newText)
                )
            values.discard(action.path)
            native = NativeFileCall(credential_fields=tuple(values))
            self._check_action(action, native)
        except (
            ScopedReadError,
            SecretAdmissionError,
            WorkspaceTargetError,
            ValidationError,
        ):
            raise PolicyFileRefused() from None

        async def execute(
            evidence: PolicyFileEvidence,
            cutoff: int,
            current: Callable[[], bool],
            bind_stop: FileStopBinding | None,
        ) -> str:
            try:
                if isinstance(action, ReadAction):
                    if evidence != "by_name":
                        raise PolicyFileRefused()
                    read = ReadCall(
                        self._attempt, self._session, native, action, cutoff, current
                    )
                    prepared = await self.prepare(read)
                    if (
                        self._staged_target is not None
                        and prepared.target != self._staged_target
                    ):
                        self.stop()
                        raise PolicyFileRefused()
                    return await self.complete(
                        prepared.handle, ReadAdmission(read, prepared.target)
                    )
                proof = checked_mutation_proof(evidence)
                authority = MutationAuthority(current)
                unbind = bind_stop(authority.revoke) if bind_stop is not None else None
                try:
                    mutation = MutationCall(
                        self._attempt, self._session, native, action, cutoff, authority
                    )
                    changed = await self.prepare_mutation(mutation)
                    observed = await self.complete_mutation(
                        changed.handle, MutationAdmission(mutation, proof)
                    )
                finally:
                    if unbind is not None:
                        unbind()
                    authority.revoke()
                if (
                    observed.effect is not MutationEffect.APPLIED
                    or not observed.delivered
                    or not observed.released
                ):
                    raise PolicyFileRefused()
                return "File operation applied."
            except (ScopedReadError, SecretAdmissionError, ValidationError):
                raise PolicyFileRefused() from None

        return execute

    async def prepare(self, call: ReadCall) -> PreparedRead:
        prepared = await self._prepare(call)
        if not isinstance(prepared, PreparedRead):
            raise ScopedReadError(ReadFailure.REJECTED)
        return prepared

    async def prepare_mutation(self, call: MutationCall) -> PreparedMutation:
        prepared = await self._prepare(call)
        if not isinstance(prepared, PreparedMutation):
            raise ScopedReadError(ReadFailure.REJECTED)
        return prepared

    async def _prepare(
        self, call: ReadCall | MutationCall
    ) -> PreparedRead | PreparedMutation:
        if self._active is not None:
            raise ScopedReadError(ReadFailure.BUSY)
        if call.attempt is not self._attempt or call.session is not self._session:
            raise ScopedReadError(ReadFailure.REJECTED)
        try:
            validate_workspace_path(call.action.path, str(self._checkout.path))
            self._check_action(call.action, call.native_call)
        except (WorkspaceTargetError, SecretAdmissionError):
            raise ScopedReadError(ReadFailure.REJECTED) from None
        call.native_call.claim()
        self._generation += 1
        owned = OwnedFile(call, self._generation, self._observe_failure)
        self._active = owned
        owned.task = asyncio.create_task(self._run(owned))
        result = await self._wait(owned, owned.prepared)
        return result[0]

    async def complete(self, handle: object, admission: ReadAdmission) -> str:
        owned, task = self._admit(handle, admission)
        body = await self._wait(owned, task)
        if not isinstance(body, str):
            raise ScopedReadError(ReadFailure.LOST)
        return body

    async def complete_mutation(
        self, handle: MutationHandle, admission: MutationAdmission
    ) -> MutationObservation:
        owned, task = self._admit(handle, admission)
        try:
            await self._wait(owned, task)
        except ScopedReadError as error:
            owned.stop(error.reason)
        return handle.observe()

    def _admit(
        self, handle: object, admission: ReadAdmission | MutationAdmission
    ) -> tuple[OwnedFile, asyncio.Task[str | MutationTerminal | None]]:
        owned = self._active
        if (
            owned is None
            or handle is not owned.handle
            or isinstance(admission, MutationAdmission) != (owned.mutation is not None)
            or owned.completing
            or owned.task is None
            or not owned.prepared.done()
        ):
            raise ScopedReadError(ReadFailure.REJECTED)
        owned.completing = True
        prepared = owned.prepared.result()
        if (
            admission.call is not owned.call
            or prepared is None
            or (
                admission.proof is not ReadProof.INDEPENDENT
                and admission.proof != prepared[0].target
            )
        ):
            owned.stop(ReadFailure.REJECTED)
        else:
            owned.admitted.set_result(prepared[1])
        return owned, owned.task

    async def _wait(self, owned: OwnedFile, result: Future[Result | None]) -> Result:
        owned.waiter = asyncio.current_task()
        owned.cancellations = 0 if owned.waiter is None else owned.waiter.cancelling()
        accepted = False
        try:
            value = await asyncio.shield(result)
            if value is None:
                raise ScopedReadError(owned.failure or ReadFailure.UNRESOLVED)
            self._check(owned)
            accepted = True
            return value
        except asyncio.CancelledError:
            owned.stop(ReadFailure.STOPPED)
            raise
        finally:
            owned.waiter = None
            if owned.handoff and result is owned.task:
                if owned.mutation is not None:
                    owned.mutation.delivered = accepted
                self._report(owned, True, delivered=accepted)

    async def settle(self, cutoff: int) -> bool:
        owned = self._active
        if owned is None:
            return True
        owned.stop(ReadFailure.STOPPED)
        if owned.task is None:
            return False
        try:
            await wait_future(owned.task, cutoff, self._clock)
        except ChannelError:
            return False
        if self._clock.monotonic_ns() >= cutoff:
            return False
        if self._active is not owned:
            return True
        if owned.native_unresolved:
            return False
        retry = owned.retry
        if retry is None or retry.done():
            retry = owned.retry = asyncio.create_task(self._retry(owned))
        try:
            await wait_future(retry, cutoff, self._clock)
        except ChannelError:
            return False
        return retry.result() and self._clock.monotonic_ns() < cutoff

    def _check(self, owned: OwnedFile) -> None:
        if self._staged_process is not None and not self._staged_process.current():
            owned.stop(ReadFailure.STOPPED)
        self._observe_failure(owned)
        if owned.failure is not None:
            raise ScopedReadError(owned.failure)

    def _observe_failure(self, owned: OwnedFile) -> None:
        if owned.failure is not None:
            return
        waiter = owned.waiter
        if waiter is not None and waiter.cancelling() > owned.cancellations:
            owned.stop(ReadFailure.STOPPED)
        elif self._clock.monotonic_ns() < owned.call.cutoff_ns and (
            self._secrets.released or not owned.current()
        ):
            owned.stop(ReadFailure.LOST)
        elif waiter is not None and waiter.cancelling() > owned.cancellations:
            owned.stop(ReadFailure.STOPPED)
        elif self._clock.monotonic_ns() >= owned.call.cutoff_ns:
            owned.stop(ReadFailure.EXPIRED)

    def _verify(self, cutoff: int) -> None:
        self._checkout.verify(self._checkout.path, cutoff, self._clock)

    def _check_action(self, action: FileAction, native: NativeFileCall) -> None:
        spellings = self._secrets.result_spellings()
        if any(
            secret in value
            for value in (action.path, *native.credential_fields)
            for secret in spellings
        ):
            raise ScopedReadError(ReadFailure.REJECTED)

    def _launch(self, owned: OwnedFile, cutoff: int) -> GatedProcess:
        environment = candidate_environment(
            cwd=self._checkout.path,
            attempt_token=self._attempt_token,
            workload={},
            secrets={},
            harness_credentials={},
            adapter={},
        )
        operation = owned.correlation.operation
        launch = ProcessLaunch(
            executable=sys.executable,
            argv=(sys.executable, "-I", "-m", ROLE_MODULE, str(cutoff)),
            environment=tuple(
                EnvironmentVariable(name=name, value=value)
                for name, value in environment.items()
            ),
            working_directory_resource_id=operation,
            stdin=None,
            stdout=None,
            stderr=ProcessOutput.CAPTURE,
            domain=ProcessDomain.DETACHED,
        )
        return start_gated(
            launch,
            operation,
            self._checkout.anchor.descriptor,
            owned.call.cutoff_ns,
            self._clock,
            self._identities,
            raw_stdio=True,
            wait_owner=self._reaper,
        )

    async def _read(
        self,
        owned: OwnedFile,
        gate: GatedProcess,
        registration: ProcessRegistration,
        channel: BoundedChannel,
        prepare: Prepare,
    ) -> bytes | MutationTerminal | None:
        cutoff = owned.call.cutoff_ns
        try:
            ready, _ = await receive(channel, cutoff, Frame.READY, RoleReady)
            self._check(owned)
            if (
                ready != prepare.ready
                or gate.registration is not registration
                or registration.acquisition_operation_id != prepare.call.operation
                or gate.observe(cutoff).condition is not ProcessCondition.LIVE
            ):
                raise ScopedReadError(ReadFailure.REJECTED)
            owned.ready.set_result(None)
            prepared, payload = await receive(channel, cutoff, Frame.PREPARED, Prepared)
            if prepared.call != prepare.call or prepared.action != digest(
                record_bytes(prepare.action)
            ):
                raise ChannelError(ChannelFailure.MALFORMED)
            if isinstance(prepared.outcome, Refused):
                await channel.expect_eof(cutoff)
                if owned.mutation is not None:
                    await self._settled_exit(gate, cutoff)
                raise ScopedReadError(ReadFailure.REFUSED)
            self._check(owned)
            proof = prepared.outcome.target
            confirmed: PreparedRead | PreparedMutation
            if owned.mutation is None:
                if not isinstance(proof, WorkspaceTargetProof) or isinstance(
                    proof, ExistingMutationProof
                ):
                    raise ChannelError(ChannelFailure.MALFORMED)
                confirmed = PreparedRead(owned.handle, proof)
            else:
                if not isinstance(
                    proof, (ExistingMutationProof, AbsentMutationProof)
                ) or (
                    isinstance(proof, AbsentMutationProof)
                    and (
                        isinstance(prepare.action, EditAction)
                        or proof.resolved.rsplit("/", 1)[-1] != proof.leaf
                    )
                ):
                    raise ChannelError(ChannelFailure.MALFORMED)
                if proof.lexical != prepare.action.path.removeprefix(
                    str(self._checkout.path) + "/"
                ):
                    raise ChannelError(ChannelFailure.MALFORMED)
                if not isinstance(owned.handle, MutationHandle):
                    raise ChannelError(ChannelFailure.MALFORMED)
                confirmed = PreparedMutation(owned.handle, proof)
            owned.prepared.set_result((confirmed, digest(payload)))
            done, _ = await receive(
                channel, cutoff, Frame.DONE, Done, received=owned.first_terminal_byte
            )
            if done.commit != owned.commit:
                raise ChannelError(ChannelFailure.MALFORMED)
            if owned.mutation is not None:
                receipt = done.outcome
                if isinstance(receipt, ReadSize):
                    raise ChannelError(ChannelFailure.MALFORMED)
                if isinstance(prepare.action, WriteAction) and (
                    isinstance(receipt, EditRefused)
                    or (
                        isinstance(receipt, MutationSize)
                        and receipt.size != len(prepare.action.content.encode("utf-8"))
                    )
                ):
                    raise ChannelError(ChannelFailure.MALFORMED)
                owned.mutation.receipt = receipt
                await channel.expect_eof(cutoff)
                return receipt
            if isinstance(done.outcome, Refused):
                await channel.expect_eof(cutoff)
                raise ScopedReadError(ReadFailure.REFUSED)
            if not isinstance(done.outcome, ReadSize):
                raise ChannelError(ChannelFailure.MALFORMED)
            length = done.outcome.size
            _, body = await channel.read_typed_frame(cutoff, {Frame.READ_BODY: length})
            if len(body) != length:
                raise ChannelError(ChannelFailure.MALFORMED)
            await channel.expect_eof(cutoff)
            return body
        except (ScopedReadError, ChannelError, ProcessError, OSError) as error:
            self._fail(owned, error)
            return None

    async def _execute(
        self, owned: OwnedFile, native: NativeExecutor
    ) -> str | MutationTerminal:
        self._check(owned)
        cutoff = owned.call.cutoff_ns
        child_cutoff = mapped_deadline_ns(cutoff, self._clock)
        if not 0 < child_cutoff <= MAX_CUTOFF:
            raise ScopedReadError(ReadFailure.REJECTED)
        if self._staged_process is not None:
            if owned.mutation is not None:
                raise ScopedReadError(ReadFailure.REJECTED)
            await self._staged_process.before_spawn(owned.correlation.operation, cutoff)
            self._check(owned)
        gate = owned.gate = self._launch(owned, child_cutoff)
        registration = await gate.prepare()

        def prove_checkout() -> RoleReady:
            self._verify(cutoff)
            system_root = PhysicalFileKey.observe(os.stat("/"))
            return RoleReady(
                version="1", root=checkout_root_proof(self._checkout, system_root)
            )

        ready = await native.run(prove_checkout)
        if self._staged_process is not None:
            await self._staged_process.before_activation(registration, cutoff)
        self._check(owned)
        owned.activating = True
        await gate.acknowledge()
        channel = gate.borrow_channel(registration)
        prepare = Prepare(
            call=owned.correlation,
            ready=ready,
            action=owned.call.action,
            cutoff=child_cutoff,
        )
        reader = asyncio.create_task(
            self._read(owned, gate, registration, channel, prepare)
        )

        @contextmanager
        def guard() -> Generator[bool]:
            self._check(owned)
            yield gate.registration is registration

        @contextmanager
        def prepare_guard() -> Generator[bool]:
            self._check_action(prepare.action, owned.call.native_call)
            with guard() as allowed:
                yield allowed

        try:
            await owned.ready
            await send(channel, cutoff, Frame.PREPARE, prepare, guard=prepare_guard)
            prepared = await owned.admitted
            if self._prepared_read is not None and owned.mutation is None:
                await self._prepared_read(registration)
            await native.run(lambda: self._verify(cutoff))
            self._check(owned)
            owned.commit = Commit(
                call=owned.correlation,
                prepared=prepared,
                challenge=new_operation_id(),
            )
            await send(
                channel,
                cutoff,
                Frame.COMMIT,
                owned.commit,
                guard=guard,
                sent=owned.mark_issued,
            )
            body = await reader
            if body is None:
                raise ScopedReadError(owned.failure or ReadFailure.LOST)
        finally:
            reader.cancel()
            await observed(reader)
        await self._settled_exit(gate, cutoff)
        self._check(owned)
        if not isinstance(body, bytes):
            return body
        body.decode("utf-8")
        masked = bytearray()

        def retain(text: str) -> None:
            encoded = text.encode("utf-8")
            if len(masked) + len(encoded) > READ_BYTES:
                raise ScopedReadError(ReadFailure.REFUSED)
            masked.extend(encoded)

        with self._secrets.stream_masker(retain) as masker:
            masker.feed(body)
        return masked.decode("utf-8")

    async def _settled_exit(self, gate: GatedProcess, cutoff: int) -> None:
        await gate.settle(cutoff)
        await gate.drain(cutoff)
        if gate.release(cutoff) != 0 or gate.gate_close_failed:
            raise ScopedReadError(ReadFailure.LOST)

    def _fail(self, owned: OwnedFile, error: BaseException) -> None:
        if isinstance(error, ScopedReadError):
            owned.stop(error.reason)
        elif (
            isinstance(error, ChannelError) and error.reason is ChannelFailure.DEADLINE
        ) or (
            isinstance(error, BoundCheckoutError)
            and error.reason is CheckoutFailure.DEADLINE
        ):
            owned.stop(ReadFailure.EXPIRED)
        else:
            owned.stop(ReadFailure.LOST)

    async def _run(self, owned: OwnedFile) -> str | MutationTerminal | None:
        native = NativeExecutor(1, 1)
        job = asyncio.create_task(self._execute(owned, native))
        stop = asyncio.create_task(owned.stopped.wait())
        expiry = asyncio.create_task(self._clock.sleep_until(owned.call.cutoff_ns))
        result: str | MutationTerminal | None = None
        try:
            await asyncio.wait((job, stop, expiry), return_when=asyncio.FIRST_COMPLETED)
            if expiry.done():
                expiry.result()
                owned.stop(ReadFailure.EXPIRED)
            if job.done():
                result = job.result()
        except (
            ScopedReadError,
            BoundCheckoutError,
            ChannelError,
            ProcessError,
            NativeIOUnresolved,
            OSError,
            ValidationError,
            UnicodeError,
            SecretRevealRefused,
            SecretAdmissionError,
        ) as error:
            self._fail(owned, error)
        finally:
            for task in (job, stop, expiry):
                task.cancel()
            closed = await self._close(owned)
            await asyncio.gather(job, stop, expiry, return_exceptions=True)
            try:
                await native.close()
            except NativeIOUnresolved:
                owned.native_unresolved = True
                closed = False
            if result is not None:
                self._observe_failure(owned)
            if closed:
                owned.mark_released()
                self._active = None
            if not owned.prepared.done():
                owned.prepared.set_result(None)
            owned.handoff = closed and owned.failure is None and result is not None
            if not owned.handoff:
                self._report(owned, closed)
        return result if owned.handoff else None

    def _report(
        self, owned: OwnedFile, released: bool, *, delivered: bool = False
    ) -> None:
        if self._log is not None:
            failure = ReadFailure.LOST if released else ReadFailure.UNRESOLVED
            outcome = "settled" if delivered else owned.failure or failure
            effect: dict[str, str] = {}
            if owned.mutation is not None:
                observed = owned.mutation.observe()
                effect["effect"] = observed.effect
                if delivered and observed.effect is MutationEffect.REFUSED:
                    outcome = ReadFailure.REFUSED
            self._log.emit_at(
                Level.INFO if outcome == "settled" else Level.WARNING,
                SCOPED_FILE,
                outcome=outcome,
                issued=owned.issued,
                released=released,
                **effect,
            )

    async def _retry(self, owned: OwnedFile) -> bool:
        if not await self._close(owned):
            return False
        owned.mark_released()
        self._active = None
        return True

    async def _close(self, owned: OwnedFile) -> bool:
        gate = owned.gate
        if gate is None or gate.closed:
            return gate is None or not gate.gate_close_failed
        if not owned.activating:
            try:
                await gate.release_unactivated(self._clock.monotonic_ns() + SCAN_NS)
            except ChannelError as error:
                if error.reason is not ChannelFailure.DEADLINE:
                    return False
            except (OSError, ProcessError):
                return False
            else:
                return gate.closed and not gate.gate_close_failed
        if gate.registration is None:
            return False
        deadline = self._clock.monotonic_ns() + GRACE_NS
        for interrupt, limit in (
            (signal.SIGTERM, deadline),
            (signal.SIGKILL, deadline + SCAN_NS),
        ):
            try:
                if gate.returncode is not None:
                    gate.release(limit)
                else:
                    signalled = gate.signal(interrupt, limit)
                    if signalled is SignalResult.MISMATCH:
                        return False
                    if owned.activating:
                        await gate.settle(limit)
                        await gate.drain(limit)
                        gate.release(limit)
                    elif signalled is SignalResult.UNKNOWN:
                        return False
                    else:
                        await gate.release_unactivated(limit)
            except ChannelError as error:
                if error.reason is ChannelFailure.DEADLINE:
                    continue
                return False
            except (OSError, ProcessError):
                return False
            return gate.closed and not gate.gate_close_failed
        return False
