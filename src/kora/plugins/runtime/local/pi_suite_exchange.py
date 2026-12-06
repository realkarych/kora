import asyncio
import hashlib
import socket
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, nullcontext
from enum import IntEnum
from typing import Annotated, Literal, cast

from pydantic import ConfigDict, Field, Json, StrictBool, TypeAdapter
from pydantic_core import to_json

from kora.ir.json import JsonShapeError, JsonValue, json_text_remaining
from kora.ir.node import ToolPolicy
from kora.ir.vcs_ref_json import lexical_depth_valid
from kora.plugins.harness.pi.file_call import FileRequest
from kora.plugins.harness.pi.staged import PiSuiteInput, PiSuiteOutcome, PiSuiteSummary
from kora.plugins.runtime.local.installation import RunnerRefused
from kora.protocols.common import BoundaryModel
from kora.protocols.harness import EventSink, PermissionDeniedData
from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import OperationId, new_operation_id
from kora.protocols.policy import PolicyClient, PolicyLayers, ToolCallRequest
from kora.protocols.time import Clock
from kora.protocols.vcs import WorkspaceRef
from kora.runner.channels import (
    TYPED_HEADER,
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
    wait_future,
)
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import PeerRefused, kernel_source


class Frame(IntEnum):
    DIGEST = 1
    CREDENTIAL_READY = 2
    INPUT = 3
    FILE = 4
    VETO = 5
    RESULT = 6
    CONTINUE = 7
    OUTCOME = 8


PAYLOAD_BYTES = 4096 - TYPED_HEADER.size
CHALLENGE_BYTES = 32
WRAPPER_DEPTH, WRAPPER_TOKENS = 4, 72
BOUNDS = {
    Frame.DIGEST: 64,
    Frame.CREDENTIAL_READY: CHALLENGE_BYTES,
    Frame.INPUT: PAYLOAD_BYTES,
    Frame.FILE: 8192,
    Frame.OUTCOME: PAYLOAD_BYTES,
}
IDENTIFIER = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
]
STAGED_JSON_CONFIG = ConfigDict(cache_strings=False, hide_input_in_errors=True)
STAGED_JSON = TypeAdapter[object](Json[object], config=STAGED_JSON_CONFIG)
INPUT = TypeAdapter(PiSuiteInput)
OUTCOME = TypeAdapter(PiSuiteOutcome)
DIGEST = TypeAdapter(Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")])


class StagedFile(BoundaryModel):
    turn: IDENTIFIER
    call: IDENTIFIER
    tool: Literal["Read", "Edit", "Write"]
    path: Annotated[str, Field(min_length=1, max_length=1024, repr=False)]
    challenge: Annotated[OperationId, Field(max_length=32)]


class StagedSwitch(BoundaryModel):
    challenge: OperationId
    proceed: StrictBool


class PiSuiteLimit(Exception):
    pass


def payload_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def remaining_json_text(value: str | None, remaining: int) -> int:
    try:
        return json_text_remaining(value, remaining)
    except JsonShapeError:
        raise ChannelError(ChannelFailure.CAPACITY) from None


def encoded_input(value: PiSuiteInput) -> bytes:
    metadata = len(b'{"prompt":,"append":,"max_events":}')
    remaining = PAYLOAD_BYTES - CHALLENGE_BYTES - metadata
    remaining -= 4 if value.max_events is None else 1
    remaining_json_text(value.append, remaining_json_text(value.prompt, remaining))
    return INPUT.dump_json(value)


def encoded_outcome(value: PiSuiteOutcome) -> bytes:
    metadata = OUTCOME.dump_json(value, exclude={"terminal"})
    remaining_json_text(
        value.terminal, PAYLOAD_BYTES - len(metadata) - len(b',"terminal":')
    )
    return OUTCOME.dump_json(value)


def require_match(current: bool) -> None:
    if not current:
        raise RunnerRefused("fenced")


class PiSuiteWire:
    def __init__(
        self,
        endpoint: socket.socket,
        clock: Clock,
        deadline: int,
        current: Callable[[], bool],
    ) -> None:
        self.endpoint = endpoint
        self.channel = BoundedChannel(endpoint, clock, cutoff_ns=deadline)
        self.clock = clock
        self.deadline = deadline
        self.current = current

    @asynccontextmanager
    async def stop_with(self, stopped: asyncio.Event) -> AsyncGenerator[None]:
        async def close_on_stop() -> None:
            await stopped.wait()
            self.channel.close()

        stopping = asyncio.create_task(close_on_stop())
        try:
            yield
        finally:
            try:
                await cancel_task(stopping)
            finally:
                self.channel.close()

    async def send(
        self, kind: Frame, payload: bytes, sent: Callable[[], None] | None = None
    ) -> None:
        if not 0 < len(payload) <= BOUNDS.get(kind, 512):
            raise ChannelError(ChannelFailure.CAPACITY)
        await self.channel.write_typed_frame(
            kind,
            payload,
            self.deadline,
            guard=lambda: nullcontext(self.quiet()),
            sent=sent,
        )

    async def read(self, *kinds: Frame) -> tuple[Frame, bytes]:
        kind, payload = await self.channel.read_typed_frame(
            self.deadline, {kind: BOUNDS.get(kind, 512) for kind in kinds}
        )
        if not payload:
            raise ChannelError(ChannelFailure.MALFORMED)
        if kind not in (Frame.DIGEST, Frame.CREDENTIAL_READY):
            if not lexical_depth_valid(payload, WRAPPER_DEPTH, WRAPPER_TOKENS):
                raise ChannelError(ChannelFailure.MALFORMED)
        require_match(self.current())
        return Frame(kind), payload

    def quiet(self) -> bool:
        if not self.current():
            return False
        try:
            self.endpoint.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return False


class PiSuiteExchange:
    def __init__(self, wire: PiSuiteWire, digest: str) -> None:
        self.wire = wire
        self.digest = digest
        self.lost = asyncio.Event()
        self.pending: tuple[Frame, asyncio.Future[bytes]] | None = None
        self.limited = False

    def can_dispatch(self) -> bool:
        return not self.lost.is_set() and self.wire.quiet()

    async def watch(self) -> None:
        try:
            while True:
                await self.wire.channel.wait_readable()
                pending = self.pending
                if pending is None:
                    raise ChannelError(ChannelFailure.MALFORMED)
                kind, reply = pending
                _, payload = await self.wire.read(kind)
                if kind is Frame.DIGEST:
                    await self.wire.channel.expect_eof(self.wire.deadline)
                    require_match(self.wire.current())
                if reply.done():
                    raise ChannelError(ChannelFailure.CLOSED)
                self.pending = None
                reply.set_result(payload)
                if kind is Frame.DIGEST:
                    return
                del pending, reply, payload
        except (ChannelError, OSError, RunnerRefused):
            return
        finally:
            self.lost.set()
            if self.pending is not None and not self.pending[1].done():
                self.pending[1].set_exception(ChannelError(ChannelFailure.CLOSED))

    async def ask(self, kind: Frame, payload: bytes, reply: Frame) -> bytes:
        require_match(self.can_dispatch())
        future = asyncio.get_running_loop().create_future()

        def sent() -> None:
            self.pending = reply, future
            if kind is Frame.OUTCOME:
                self.wire.endpoint.shutdown(socket.SHUT_WR)

        try:
            await self.wire.send(kind, payload, sent)
            del payload
            await wait_future(future, self.wire.deadline, self.wire.clock)
            return future.result()
        finally:
            future.cancel()
            self.pending = None

    async def inputs(self) -> PiSuiteInput:
        challenge = new_operation_id().encode()
        raw = await self.ask(Frame.CREDENTIAL_READY, challenge, Frame.INPUT)
        require_match(raw.startswith(challenge))
        payload = raw[CHALLENGE_BYTES:]
        del raw
        require_match(payload_digest(payload) == self.digest)
        parsed = INPUT.validate_json(payload)
        self.limited = parsed.max_events == 3
        return parsed

    async def decide(self, call: FileRequest, path: str) -> bool:
        packet = StagedFile.model_validate(
            {
                "turn": call.turn,
                "call": call.id,
                "tool": call.name.capitalize(),
                "path": path,
                "challenge": new_operation_id(),
            }
        )
        return await self.check_reply(Frame.FILE, packet, Frame.VETO)

    async def result(self, *, denied: bool) -> None:
        packet = StagedSwitch(challenge=new_operation_id(), proceed=not denied)
        proceed = await self.check_reply(Frame.RESULT, packet, Frame.CONTINUE)
        if self.limited:
            require_match(not proceed)
            raise PiSuiteLimit()
        require_match(proceed)

    async def check_reply(
        self, frame: Frame, packet: StagedFile | StagedSwitch, reply: Frame
    ) -> bool:
        decision = StagedSwitch.model_validate_json(
            await self.ask(frame, to_json(packet), reply)
        )
        require_match(decision.challenge == packet.challenge)
        return decision.proceed


async def run_pi_exchange(
    wire: PiSuiteWire,
    inputs: bytes,
    digest: str,
    workspace: WorkspaceRef,
    policy: PolicyClient,
    sink: EventSink,
) -> PiSuiteSummary:
    await wire.send(Frame.DIGEST, digest.encode())
    _, ready = await wire.read(Frame.CREDENTIAL_READY)
    TypeAdapter(OperationId).validate_python(ready.decode("ascii"))
    await wire.send(Frame.INPUT, ready + inputs)
    del ready, inputs
    turns = 0
    denials: list[PermissionDeniedData] = []
    rules = ToolPolicy(allow=("Read",))
    while True:
        kind, response = await wire.read(Frame.FILE, Frame.OUTCOME)
        decoded = cast(JsonValue, STAGED_JSON.validate_python(response))
        if kind is Frame.OUTCOME:
            usage = decoded.get("usage") if isinstance(decoded, dict) else None
            if isinstance(usage, list) and len(usage) > 1:
                raise ChannelError(ChannelFailure.CAPACITY)
            native = OUTCOME.validate_python(decoded)
            require_match(all(not row.source for row in native.usage))
            receipt = payload_digest(response).encode()
            del decoded, response, usage
            summary = PiSuiteSummary(
                outcome=native, denials=tuple(denials), turns=turns
            )
            await wire.channel.wait_readable()
            require_match(wire.endpoint.recv(1) == b"")
            await wire.channel.write_typed_frame(
                Frame.DIGEST,
                receipt,
                wire.deadline,
                guard=lambda: nullcontext(wire.current()),
            )
            return summary
        call = StagedFile.model_validate(decoded)
        del decoded, response
        require_match(sink.enforcement().action == "continue")
        turns += 1
        sink.emit("turn", {"message_id": call.turn, "truncated": False})
        sink.emit(
            "tool_call",
            {"tool": call.tool, "tool_use_id": call.call, "output_channel": False},
        )
        decision = await policy.decide(
            ToolCallRequest(
                "pi",
                call.tool,
                call.call,
                None,
                {"file_path": call.path},
                workspace,
                "conformance.pi",
            ),
            PolicyLayers(namespace=rules, node=rules),
            (),
        )
        request = StagedSwitch(challenge=call.challenge, proceed=decision.allow)
        await wire.send(Frame.VETO, to_json(request))
        _, response = await wire.read(Frame.RESULT)
        result = StagedSwitch.model_validate_json(response)
        require_match(not result.proceed or (decision.allow and call.tool == "Read"))
        if not result.proceed:
            denial = PermissionDeniedData(
                tool=call.tool,
                tool_use_id=call.call,
                source="policy",
                code="not_allowed",
            )
            denials.append(denial)
            sink.emit("permission_denied", denial.model_dump(mode="json"))
        sink.emit(
            "tool_result",
            {
                "tool_use_id": call.call,
                "is_error": not result.proceed,
                "truncated": False,
            },
        )
        del response, call, request, decision
        reply = StagedSwitch(
            challenge=result.challenge, proceed=sink.enforcement().action == "continue"
        )
        await wire.send(Frame.CONTINUE, to_json(reply))


async def accept_pi_fixture(
    listener: socket.socket,
    fixture: ProcessIdentity,
    clock: Clock,
    deadline: int,
    stopped: asyncio.Event,
) -> socket.socket:
    source = kernel_source(NativeIdentityReader())
    accepting = asyncio.create_task(asyncio.get_running_loop().sock_accept(listener))
    stopping = asyncio.create_task(stopped.wait())
    accepted = False
    try:
        async with asyncio.timeout(
            max(0, (deadline - clock.monotonic_ns()) / 1_000_000_000)
        ):
            await asyncio.wait(
                (accepting, stopping), return_when=asyncio.FIRST_COMPLETED
            )
        if stopped.is_set() or clock.monotonic_ns() >= deadline:
            raise RunnerRefused("fenced")
        endpoint, _ = accepting.result()
        if source.attest(endpoint, source.stamp()) != fixture:
            raise RunnerRefused("fenced")
        accepted = True
        return endpoint
    except PeerRefused:
        raise RunnerRefused("fenced") from None
    finally:
        await cancel_task(accepting)
        await cancel_task(stopping)
        if not accepted and not accepting.cancelled() and accepting.exception() is None:
            accepting.result()[0].close()
