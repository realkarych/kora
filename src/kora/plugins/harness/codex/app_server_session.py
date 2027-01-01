import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from kora.plugins.harness.codex.app_server_errors import (
    ErrorObservation,
    NativeErrorInfo,
    TurnErrors,
    decode_error_info,
    reject_premature_error,
)
from kora.plugins.harness.codex.app_server_messages import (
    CompletedMessage,
    TurnMessages,
    reject_premature_message,
)
from kora.plugins.harness.codex.app_server_rpc import (
    AppServerRpc,
    BeforeWrite,
    Notification,
)
from kora.plugins.harness.codex.app_server_tools import (
    ToolCounts,
    ToolObservation,
    TurnTools,
    reject_premature_tool,
)
from kora.plugins.harness.codex.app_server_turn import (
    MAX_FINAL_MESSAGE_BYTES,
    TerminalStatus,
    TurnCompletion,
    observe_app_server_turn,
)
from kora.plugins.harness.codex.app_server_usage import (
    ConfirmedUsage,
    TurnUsage,
    UsageChange,
    UsageObserver,
    UsageSnapshot,
    decode_usage,
    reject_premature_usage,
)


class SessionFailure(StrEnum):
    ALREADY_USED = "session_already_used"
    PENDING_MESSAGE_LIMIT = "session_pending_message_limit"


class SessionRefused(Exception):
    def __init__(self, reason: SessionFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, repr=False)
class TurnObservations:
    turn_id: str | None = None
    usage: UsageSnapshot | None = None
    usage_gap: bool = False
    message_count: int = 0
    latest_message: CompletedMessage | None = None
    latest_error: ErrorObservation | None = None
    terminal_status: TerminalStatus | None = None
    final_message: CompletedMessage | None = None
    terminal_error: NativeErrorInfo | None = None
    tool_counts: ToolCounts = ToolCounts()
    latest_tool: ToolObservation | None = None


class AppServerTurnSession:
    def __init__(
        self,
        thread_id: str,
        *,
        max_messages: int,
        max_tools: int,
        validate_turn: Callable[[object], None] | None = None,
    ) -> None:
        self._thread_id = thread_id
        self._validate_turn = validate_turn
        self._messages = TurnMessages(
            thread_id,
            max_messages=max_messages,
            max_text_bytes=MAX_FINAL_MESSAGE_BYTES,
        )
        self._usage = TurnUsage(thread_id)
        self._errors = TurnErrors(thread_id)
        self._tools = TurnTools(thread_id, max_tools=max_tools)
        self._used = False
        self._snapshot = TurnObservations()

    def snapshot(self) -> TurnObservations:
        return self._snapshot

    def _confirmed(
        self, turn_id: str, completion: TurnCompletion | None = None
    ) -> TurnObservations:
        usage = self._usage.for_turn(turn_id)
        message = self._messages.for_turn(turn_id)
        error = self._errors.for_turn(turn_id)
        tool = self._tools.for_turn(turn_id)
        terminal_error = (
            decode_error_info(completion.error)
            if completion is not None and completion.error is not None
            else None
        )
        return TurnObservations(
            turn_id=turn_id,
            usage=usage,
            usage_gap=self._usage.observation_gap,
            message_count=self._messages.count,
            latest_message=message,
            latest_error=error,
            terminal_status=completion.status if completion is not None else None,
            final_message=completion.final_message if completion is not None else None,
            terminal_error=terminal_error,
            tool_counts=self._tools.counts,
            latest_tool=tool,
        )

    async def run(
        self,
        rpc: AppServerRpc,
        *,
        prompt: str,
        deadline: float,
        output_schema: dict[str, object] | None = None,
        images: tuple[Path, ...] = (),
        skills: tuple[tuple[str, Path], ...] = (),
        stop: asyncio.Event | None = None,
        observe: Callable[[Notification], bool | None] | None = None,
        on_started: Callable[[str], None] | None = None,
        on_waiting: Callable[[], None] | None = None,
        usage_observer: UsageObserver | None = None,
        on_message: Callable[[int, CompletedMessage], None] | None = None,
        on_tool_completed: Callable[[ToolObservation], None] | None = None,
        before_start_write: BeforeWrite | None = None,
    ) -> TurnCompletion:
        if self._used:
            on_tool_completed = None
            raise SessionRefused(SessionFailure.ALREADY_USED)
        self._used = True
        source_time: datetime | None = None
        usage_pending = False
        pending_publications: list[CompletedMessage | ToolObservation] = []
        pending_bytes = 0

        def publish_message(ordinal: int, message: CompletedMessage) -> None:
            if on_message is not None:
                rpc.check_deadline(deadline)
                on_message(ordinal, message)
                rpc.check_deadline(deadline)

        def publish_tool(tool: ToolObservation) -> None:
            try:
                if on_tool_completed is not None:
                    rpc.check_deadline(deadline)
                    on_tool_completed(tool)
                    rpc.check_deadline(deadline)
            finally:
                del tool

        def publish_usage() -> None:
            nonlocal usage_pending
            if not usage_pending or usage_observer is None:
                return
            snapshot = self._snapshot
            if snapshot.usage is not None and source_time is not None:
                usage_pending = False
                usage_observer.observe(
                    ConfirmedUsage(
                        snapshot.usage.counts, source_time, snapshot.usage_gap
                    )
                )

        def accept(notification: Notification) -> bool | None:
            nonlocal source_time, usage_pending, pending_bytes
            usage = decode_usage(notification)
            if usage is not None:
                previous_gap = self._usage.observation_gap
                change = self._usage.accept(usage)
                if usage_observer is not None:
                    if change is UsageChange.ADVANCED:
                        source_time = usage_observer.source_time()
                        usage_pending = True
                    elif self._usage.observation_gap != previous_gap:
                        usage_pending = True
            message = self._messages.accept(notification)
            self._errors.accept(notification)
            tool = self._tools.accept(notification)
            completed_tool = (
                tool if tool is not None and tool.phase == "completed" else None
            )
            turn_id = self._snapshot.turn_id
            if turn_id is not None:
                self._snapshot = self._confirmed(turn_id)
                if message is not None:
                    publish_message(self._snapshot.message_count, message)
                if completed_tool is not None:
                    publish_tool(completed_tool)
                publish_usage()
            elif message is not None and on_message is not None:
                pending_bytes += sum(
                    len(value.encode("utf-8"))
                    for value in (
                        message.thread_id,
                        message.turn_id,
                        message.message_id,
                        message.text,
                    )
                )
                if pending_bytes > MAX_FINAL_MESSAGE_BYTES:
                    raise SessionRefused(SessionFailure.PENDING_MESSAGE_LIMIT)
                pending_publications.append(message)
            elif completed_tool is not None and on_tool_completed is not None:
                pending_publications.append(completed_tool)
            return observe(notification) if observe is not None else None

        def reject_premature(notification: Notification) -> bool | None:
            reject_premature_usage(notification)
            reject_premature_message(notification)
            reject_premature_error(notification)
            reject_premature_tool(notification)
            return observe(notification) if observe is not None else None

        def started(turn_id: str) -> None:
            self._snapshot = self._confirmed(turn_id)
            if on_started is not None:
                on_started(turn_id)
            ordinal = 0
            for observation in pending_publications:
                try:
                    if isinstance(observation, CompletedMessage):
                        ordinal += 1
                        publish_message(ordinal, observation)
                    else:
                        publish_tool(observation)
                finally:
                    del observation
            pending_publications.clear()
            publish_usage()

        try:
            completion = await observe_app_server_turn(
                rpc,
                thread_id=self._thread_id,
                prompt=prompt,
                deadline=deadline,
                output_schema=output_schema,
                images=images,
                skills=skills,
                stop=stop,
                observe=accept,
                observe_before_send=reject_premature,
                validate_turn=self._validate_turn,
                on_started=started,
                on_waiting=on_waiting,
                before_start_write=before_start_write,
            )
        finally:
            on_tool_completed = None
            pending_publications.clear()
        self._snapshot = self._confirmed(completion.turn_id, completion)
        return completion
