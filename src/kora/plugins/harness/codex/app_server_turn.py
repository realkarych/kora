import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal, TypeVar, cast

from kora.plugins.harness.codex.app_server_messages import (
    CompletedMessage,
    MessageRefused,
    decode_completed_message,
)
from kora.plugins.harness.codex.app_server_rpc import (
    AppServerRpc,
    BeforeWrite,
    ControlRequest,
    Notification,
)
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure, ChatGPTRefused
from kora.plugins.harness.media_staging import MEDIA_TYPES
from kora.plugins.harness.trace_capture import bind_codex

_T = TypeVar("_T")
TerminalStatus = Literal["completed", "failed", "interrupted"]
TERMINAL_METHOD = "turn/completed"
MAX_FINAL_MESSAGE_BYTES = 1_048_576
DeclineTurn = Callable[
    [str, Callable[[Notification], bool | None], Callable[[], bool]], Awaitable[None]
]


class TurnFailure(StrEnum):
    INVALID_START = "turn_invalid_start"
    INVALID_COMPLETION = "turn_invalid_completion"
    IDENTITY_MISMATCH = "turn_identity_mismatch"
    PREMATURE_COMPLETION = "turn_premature_completion"
    DUPLICATE_COMPLETION = "turn_duplicate_completion"
    INVALID_INTERRUPT = "turn_invalid_interrupt"
    STOP_BEFORE_START = "turn_stop_before_start"
    STOP_DURING_VALIDATION = "turn_stop_during_validation"


class TurnError(Exception):
    def __init__(self, reason: TurnFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


async def wait_for_rpc(
    operation: Coroutine[object, object, _T],
    stop: asyncio.Event,
    *,
    prefer_reply: bool = False,
    on_stop: TurnFailure = TurnFailure.STOP_BEFORE_START,
) -> _T:
    reading = asyncio.create_task(operation, name="codex-rpc-read")
    stopping = asyncio.create_task(stop.wait(), name="codex-rpc-stop")
    try:
        await asyncio.wait({reading, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if not reading.done() or (stop.is_set() and not prefer_reply):
            raise TurnError(on_stop)
        return reading.result()
    finally:
        reading.cancel()
        stopping.cancel()
        await asyncio.gather(reading, stopping, return_exceptions=True)


@dataclass(frozen=True, repr=False)
class TurnCompletion:
    turn_id: str
    status: TerminalStatus
    error: dict[str, object] | None
    final_message: CompletedMessage | None = None


def object_fields(value: object, failure: TurnFailure) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TurnError(failure)
    return cast("dict[str, object]", value)


def identifier(value: object, failure: TurnFailure) -> str:
    if isinstance(value, str) and value:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            pass
        else:
            return value
    raise TurnError(failure)


def started_turn_id(reply: object) -> str:
    failure = TurnFailure.INVALID_START
    turn = object_fields(object_fields(reply, failure).get("turn"), failure)
    if turn.get("status") != "inProgress":
        raise TurnError(failure)
    return identifier(turn.get("id"), failure)


def summary_message(
    turn: dict[str, object], thread_id: str, turn_id: str
) -> CompletedMessage | None:
    if turn.get("itemsView") != "summary":
        return None
    items = turn.get("items")
    if not isinstance(items, list):
        raise TurnError(TurnFailure.INVALID_COMPLETION)
    entries = cast("list[object]", items)
    if len(entries) != 1:
        raise TurnError(TurnFailure.INVALID_COMPLETION)
    try:
        message = decode_completed_message(
            Notification(
                "item/completed",
                {"threadId": thread_id, "turnId": turn_id, "item": entries[0]},
                None,
            ),
            max_text_bytes=MAX_FINAL_MESSAGE_BYTES,
        )
    except MessageRefused:
        raise TurnError(TurnFailure.INVALID_COMPLETION) from None
    if message is None:
        raise TurnError(TurnFailure.INVALID_COMPLETION)
    return message


def terminal_observation(params: object, thread_id: str) -> TurnCompletion:
    failure = TurnFailure.INVALID_COMPLETION
    fields = object_fields(params, failure)
    reported_thread = identifier(fields.get("threadId"), failure)
    turn = object_fields(fields.get("turn"), failure)
    turn_id = identifier(turn.get("id"), failure)
    status = turn.get("status")
    if status not in ("completed", "failed", "interrupted"):
        raise TurnError(failure)
    if reported_thread != thread_id:
        raise TurnError(TurnFailure.IDENTITY_MISMATCH)
    error = turn.get("error")
    if error is not None:
        error = object_fields(error, failure)
        if status == "completed" or not isinstance(error.get("message"), str):
            raise TurnError(failure)
    return TurnCompletion(
        turn_id,
        status,
        error,
        summary_message(turn, thread_id, turn_id) if status == "completed" else None,
    )


def reject_premature_completion(notification: Notification) -> None:
    if notification.method == TERMINAL_METHOD:
        raise TurnError(TurnFailure.PREMATURE_COMPLETION)


def media_prompt(prompt: str, media: tuple[Path, ...]) -> str:
    if not media:
        return prompt
    attachments: list[dict[str, str]] = []
    for path in media:
        mime = MEDIA_TYPES.get(path.suffix.lower())
        if mime is None:
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        attachments.append({"path": str(path), "mime": mime})
    return prompt + "\n\nRead-only local attachments (JSON)\n" + json.dumps(attachments)


async def observe_app_server_turn(
    rpc: AppServerRpc,
    *,
    thread_id: str,
    prompt: str,
    deadline: float,
    observe: Callable[[Notification], bool | None] | None = None,
    observe_before_send: Callable[[Notification], bool | None] | None = None,
    validate_turn: Callable[[object], None] | None = None,
    on_waiting: Callable[[], None] | None = None,
    on_started: Callable[[str], None] | None = None,
    stop: asyncio.Event | None = None,
    output_schema: dict[str, object] | None = None,
    images: tuple[Path, ...] = (),
    skills: tuple[tuple[str, Path], ...] = (),
    before_start_write: BeforeWrite | None = None,
    decline_turn: DeclineTurn | None = None,
) -> TurnCompletion:
    identifier(thread_id, TurnFailure.INVALID_START)
    params: dict[str, object] = {
        "threadId": thread_id,
        "input": [
            {"type": "text", "text": prompt},
            *({"type": "localImage", "path": str(path)} for path in images),
            *(
                {"type": "skill", "name": name, "path": str(path)}
                for name, path in skills
            ),
        ],
    }
    if output_schema is not None:
        params["outputSchema"] = rpc.snapshot_object(output_schema)
    completion: TurnCompletion | None = None
    turn_id: str | None = None

    def observe_buffered(notification: Notification) -> bool | None:
        reject_premature_completion(notification)
        callback = observe if observe_before_send is None else observe_before_send
        return callback(notification) if callback is not None else None

    def observe_pending(notification: Notification) -> bool | None:
        nonlocal completion
        if validate_turn is not None and notification.method in (
            "turn/started",
            TERMINAL_METHOD,
        ):
            validate_turn(notification.params)
        if notification.method != TERMINAL_METHOD:
            return observe(notification) if observe is not None else None
        if completion is not None:
            raise TurnError(TurnFailure.DUPLICATE_COMPLETION)
        terminal = terminal_observation(notification.params, thread_id)
        if turn_id is not None and terminal.turn_id != turn_id:
            raise TurnError(TurnFailure.IDENTITY_MISMATCH)
        completion = terminal
        return None

    start = rpc.call(
        "turn/start",
        params,
        deadline=deadline,
        observe=observe_pending,
        observe_before_send=observe_buffered,
        before_write=before_start_write,
        check_buffered=validate_turn is not None,
    )
    if stop is None or (before_start_write is None and stop.is_set()):
        reply = await start
    else:
        reply = await wait_for_rpc(start, stop, prefer_reply=True)
    turn_id = started_turn_id(reply)
    if validate_turn is not None:
        validate_turn(reply)
    del reply
    if completion is not None and completion.turn_id != turn_id:
        raise TurnError(TurnFailure.IDENTITY_MISMATCH)
    rpc.check_deadline(deadline)
    if on_started is not None:
        on_started(turn_id)
    bind_codex(thread_id, turn_id)
    if completion is None and on_waiting is not None:
        on_waiting()
    if completion is None and decline_turn is not None:
        await decline_turn(turn_id, observe_pending, lambda: completion is not None)
    elif completion is None and stop is not None:

        def accept_interrupt(reply: object) -> None:
            if not isinstance(reply, dict) or reply:
                raise TurnError(TurnFailure.INVALID_INTERRUPT)

        await rpc.receive_until(
            deadline=deadline,
            observe=observe_pending,
            complete=lambda: completion is not None,
            control=ControlRequest(
                stop,
                "turn/interrupt",
                {"threadId": thread_id, "turnId": turn_id},
                accept_interrupt,
            ),
        )
    while completion is None:
        await rpc.receive(deadline=deadline, observe=observe_pending)
    if validate_turn is not None:
        trailing = rpc.observe_trailing(deadline=deadline, observe=observe_pending)
        if stop is None:
            await trailing
        else:
            await wait_for_rpc(
                trailing,
                stop,
                prefer_reply=True,
                on_stop=TurnFailure.STOP_DURING_VALIDATION,
            )
    return completion
