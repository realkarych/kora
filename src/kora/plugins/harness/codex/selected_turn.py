import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Protocol

from kora.ir.json import parse_json_object
from kora.observability.redaction import SecretRegistry
from kora.plugins.harness.codex.app_server_approval import ApprovalTurn
from kora.plugins.harness.codex.app_server_rpc import (
    AppServerRpc,
    BeforeWrite,
    DeclineControl,
    Notification,
    RpcError,
    RpcFailure,
)
from kora.plugins.harness.codex.app_server_session import AppServerTurnSession
from kora.plugins.harness.codex.app_server_startup import StartupIdentity
from kora.plugins.harness.codex.app_server_turn import (
    TurnCompletion,
    TurnError,
    TurnFailure,
    observe_app_server_turn,
)
from kora.plugins.harness.codex.app_server_usage import UsageObserver
from kora.plugins.harness.codex.selected_startup import (
    SelectedEnvironment,
    prepare_selected_environment,
    prepare_selected_thread,
    start_selected_thread,
)
from kora.plugins.harness.codex.terminal_result import (
    TerminalResult,
    project_terminal_result,
)
from kora.plugins.harness.codex.turn_events import CodexTurnEvents
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.protocols.harness import EventSink, NativeLaunch


class BoundAppStream(Protocol):
    @property
    def stream(self) -> NativeLaunch: ...

    @property
    def stream_limit(self) -> int: ...

    def admit_root_turn(self) -> None: ...


class BoundDeclineAppStream(BoundAppStream, Protocol):
    @property
    def workspace(self) -> Path: ...

    def claim_decline_turn(self, claim: object) -> float: ...

    def admit_decline_root_turn(self, claim: object) -> None: ...

    def require_live_root_turn(self) -> None: ...

    def retire_turn(self) -> None: ...


@dataclass(frozen=True, repr=False, slots=True)
class DirectFixtureRpc:
    rpc: AppServerRpc


class BoundTurnRpc(AppServerRpc):
    def __init__(
        self,
        app: BoundAppStream,
        *,
        clock: Callable[[], float],
        next_request_id: Callable[[], int],
        max_messages: int,
    ) -> None:
        stream = app.stream
        super().__init__(
            stream.reader,
            stream.writer,
            clock=clock,
            next_request_id=next_request_id,
            max_frame_bytes=app.stream_limit,
            max_messages=max_messages,
            max_read_bytes=app.stream_limit,
        )
        self._app = app

    @property
    def rpc(self) -> AppServerRpc:
        return self

    def _admit_root_turn(self) -> None:
        self._app.admit_root_turn()

    async def _send(
        self,
        message: dict[str, object],
        deadline: float,
        before_write: BeforeWrite | None = None,
    ) -> None:
        if message.get("method") != "turn/start":
            await super()._send(message, deadline, before_write)
            return

        async def admit_root_turn() -> None:
            if before_write is not None:
                pending = before_write()
                if pending is not None:
                    await pending
                    self.check_deadline(deadline)
            self._admit_root_turn()

        await super()._send(message, deadline, admit_root_turn)


@dataclass(repr=False, slots=True)
class _DeclineClaim:
    seen_request_ids: set[int] = field(default_factory=set[int])


class BoundDeclineTurnRpc(BoundTurnRpc):
    def __init__(
        self,
        app: BoundDeclineAppStream,
        *,
        clock: Callable[[], float],
        next_request_id: Callable[[], int],
        max_messages: int,
    ) -> None:
        super().__init__(
            app, clock=clock, next_request_id=next_request_id, max_messages=max_messages
        )
        self._decline_app = app
        self._claim: _DeclineClaim | None = None

    def _admit_root_turn(self) -> None:
        if self._claim is None:
            raise RpcError(RpcFailure.UNUSABLE)
        self._decline_app.admit_decline_root_turn(self._claim)

    async def run_declining_turn(
        self,
        identity: StartupIdentity,
        expected: SelectedEnvironment,
        bearer: str,
        *,
        prompt: str,
        deadline: float,
        stop: asyncio.Event,
        observe: Callable[[Notification], bool | None] | None = None,
        on_waiting: Callable[[], None] | None = None,
    ) -> TurnCompletion:
        claim = _DeclineClaim()
        deadline = min(deadline, self._decline_app.claim_decline_turn(claim))
        self._claim = claim

        async def run() -> TurnCompletion:
            workspace = self._decline_app.workspace
            if workspace != expected.workspace:
                raise TurnError(TurnFailure.IDENTITY_MISMATCH)

            def require_running() -> None:
                if stop.is_set():
                    raise RpcError(RpcFailure.DECLINE_STOPPED)

            await prepare_selected_environment(
                self,
                identity,
                expected,
                bearer,
                deadline=deadline,
                before_write=require_running,
            )
            thread_id = await start_selected_thread(
                self,
                expected,
                deadline=deadline,
                before_write=require_running,
                approval_policy="untrusted",
            )

            async def decline_turn(
                turn_id: str,
                observe_pending: Callable[[Notification], bool | None],
                complete: Callable[[], bool],
            ) -> None:
                approval = ApprovalTurn(
                    thread_id, turn_id, str(workspace), expected.environment_id
                )
                await self._receive_declining_turn(
                    deadline=deadline,
                    observe=observe_pending,
                    complete=complete,
                    control=DeclineControl(
                        stop,
                        claim.seen_request_ids,
                        approval.observe,
                        approval.match,
                        approval.resolve,
                        self._decline_app.require_live_root_turn,
                    ),
                )

            return await observe_app_server_turn(
                self,
                thread_id=thread_id,
                prompt=prompt,
                deadline=deadline,
                observe=observe,
                on_waiting=on_waiting,
                before_start_write=require_running,
                decline_turn=decline_turn,
            )

        stopping = asyncio.create_task(stop.wait(), name="codex-rpc-stop")
        running = asyncio.create_task(run(), name="codex-rpc-turn")
        completed = False
        try:
            await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if running.done():
                result = running.result()
                if not stop.is_set() and not stopping.done():
                    completed = True
                    return result
            raise RpcError(RpcFailure.DECLINE_STOPPED)
        finally:
            self._unusable = True
            if not completed:
                self._decline_app.retire_turn()
            stopping.cancel()
            running.cancel()
            await asyncio.gather(stopping, running, return_exceptions=True)


@dataclass(frozen=True, repr=False)
class SelectedTurnInputs:
    prompt: str
    output_schema: dict[str, object] | None
    output_required: bool
    max_messages: int
    max_tools: int


async def run_selected_turn(
    control: BoundTurnRpc | DirectFixtureRpc,
    identity: StartupIdentity,
    expected: SelectedEnvironment,
    bearer: str,
    inputs: SelectedTurnInputs,
    *,
    deadline: float,
    sink: EventSink,
    registry: SecretRegistry,
    usage_message_id: str,
    source_time: Callable[[], datetime],
    next_usage_stamp: Callable[[], UsageStamp],
    stop: asyncio.Event | None = None,
) -> TerminalResult:
    rpc = control.rpc

    def require_running() -> None:
        if stop is not None and stop.is_set():
            raise TurnError(TurnFailure.STOP_BEFORE_START)

    check_deadline = partial(rpc.check_deadline, deadline)
    messages = CodexTurnEvents(sink, registry=registry, check_deadline=check_deadline)
    usage = CodexUsageEvents(
        sink,
        message_id=usage_message_id,
        next_stamp=next_usage_stamp,
        check_deadline=check_deadline,
    )
    thread_id = await prepare_selected_thread(
        rpc, identity, expected, bearer, deadline=deadline, before_write=require_running
    )
    session = AppServerTurnSession(
        thread_id, max_messages=inputs.max_messages, max_tools=inputs.max_tools
    )
    await session.run(
        rpc,
        prompt=inputs.prompt,
        deadline=deadline,
        output_schema=inputs.output_schema,
        stop=stop,
        usage_observer=UsageObserver(source_time, usage.observe),
        on_message=messages.observe,
        before_start_write=require_running,
    )
    check_deadline()
    result = project_terminal_result(
        session.snapshot(), thread_id=thread_id, output_required=inputs.output_required
    )
    if result is None:
        raise TurnError(TurnFailure.INVALID_COMPLETION)
    payload = parse_json_object(result.data.model_dump(mode="json"))
    check_deadline()
    sink.emit("result", payload)
    return result
