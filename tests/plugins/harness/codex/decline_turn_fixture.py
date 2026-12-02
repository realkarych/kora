import asyncio
import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import count
from typing import cast

from kora.plugins.harness.codex.app_server_rpc import Notification
from kora.plugins.harness.codex.app_server_turn import TurnCompletion
from kora.plugins.harness.codex.selected_startup import SelectedEnvironment
from kora.plugins.harness.codex.selected_turn import BoundDeclineTurnRpc
from kora.plugins.runtime.local.bound_native_context import BoundAppTurn
from kora.plugins.runtime.local.bound_native_launch import BoundNativeLaunch
from kora.protocols.harness import NativeLaunch
from tests.plugins.harness.codex.test_app_server_turn import TURN, completed
from tests.plugins.harness.codex.test_selected_startup import (
    BEARER,
    IDENTITY,
    OMITTED,
    SELECTED,
    THREAD_ID,
    Exchange,
    answer,
    frame,
    initialize,
    receive,
    selected_exchanges,
)
from tests.plugins.harness.codex.wire_fixture import Wire

COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_APPROVAL = "item/fileChange/requestApproval"
PROMPT = "Complete the local decline fixture."
PRIVATE = "private-decline-fixture-canary"
SAFE_COMMAND = f"printf %s {PRIVATE}"
ITEM = "fixture-item"
ROOT_REQUEST = Exchange(
    "turn/start",
    {"threadId": THREAD_ID, "input": [{"type": "text", "text": PROMPT}]},
    {"turn": {"id": TURN, "status": "inProgress", "items": []}},
)
ROOT_ACK = frame({"id": 7, "result": ROOT_REQUEST.result})
TERMINAL = completed(thread=THREAD_ID, turn=TURN)


def exchanges(
    selected: SelectedEnvironment, thread_changes: Mapping[str, object] | None = None
) -> tuple[Exchange, ...]:
    local, add, info, status, start, _ = selected_exchanges()
    cwd = str(selected.workspace)
    environment = {"environmentId": selected.environment_id, "cwd": cwd}
    thread: dict[str, object] = {
        "cwd": cwd,
        "model": selected.model,
        "modelProvider": "kora_responses",
    }
    reply: dict[str, object] = {
        **thread,
        "approvalPolicy": "untrusted",
        "approvalsReviewer": "user",
        "runtimeWorkspaceRoots": [cwd],
        "thread": {
            **thread,
            "id": THREAD_ID,
            "ephemeral": True,
            "forkedFromId": None,
            "parentThreadId": None,
            "turns": [],
            "environments": [{**environment, "runtimeWorkspaceRoots": [cwd]}],
        },
    }
    if thread_changes is not None:
        reply.update(thread_changes)
    return (
        local,
        add,
        replace(
            info,
            result={
                "shell": {"name": "bash", "path": str(selected.bash)},
                "cwd": selected.workspace.as_uri(),
            },
        ),
        status,
        replace(
            start,
            params={
                "cwd": cwd,
                "runtimeWorkspaceRoots": [cwd],
                "ephemeral": True,
                "environments": [environment],
            },
            result=reply,
        ),
    )


async def prepare(
    connection: Wire,
    selected: SelectedEnvironment,
    *,
    pending_id: int = 7,
    thread_changes: Mapping[str, object] | None = None,
) -> None:
    await initialize(connection)
    steps = (*exchanges(selected, thread_changes), ROOT_REQUEST)
    for index, exchange in enumerate(steps[: pending_id - 2], 2):
        await answer(connection, index, exchange)
    await receive(connection, pending_id, steps[pending_id - 2])


def approval_frames(
    selected: SelectedEnvironment,
    method: str = COMMAND_APPROVAL,
    *,
    request_id: object = 7,
    request_changes: Mapping[str, object] | None = None,
    item_changes: Mapping[str, object] | None = None,
) -> tuple[bytes, bytes]:
    item: dict[str, object] = {"id": ITEM, "status": "inProgress"}
    params: dict[str, object] = {
        "threadId": THREAD_ID,
        "turnId": TURN,
        "itemId": ITEM,
    }
    if method == FILE_APPROVAL:
        item.update(
            type="fileChange",
            changes=[{"path": "fixture.txt", "kind": {"type": "add"}, "diff": PRIVATE}],
        )
        params["grantRoot"] = None
    else:
        command = {"command": SAFE_COMMAND, "cwd": str(selected.workspace)}
        item.update(type="commandExecution", **command)
        params.update(kind="command", **command)
    if item_changes is not None:
        item.update(item_changes)
    if request_changes is not None:
        params.update(request_changes)
    return (
        frame(
            {
                "method": "item/started",
                "params": {"threadId": THREAD_ID, "turnId": TURN, "item": item},
            }
        ),
        frame(
            {
                "id": request_id,
                "method": method,
                "params": {
                    key: value for key, value in params.items() if value is not OMITTED
                },
            }
        ),
    )


def controller(app: BoundAppTurn, *, max_messages: int = 40) -> BoundDeclineTurnRpc:
    return BoundDeclineTurnRpc(
        app,
        clock=asyncio.get_running_loop().time,
        next_request_id=count(1).__next__,
        max_messages=max_messages,
    )


@dataclass
class DeclineWire:
    connection: Wire
    app: BoundAppTurn
    selected: SelectedEnvironment
    deadline: float
    waiting: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    observed_item: asyncio.Event = field(default_factory=asyncio.Event)

    def observe(self, notification: Notification) -> None:
        if notification.method == "item/started":
            self.observed_item.set()

    def start(
        self, rpc: BoundDeclineTurnRpc | None = None
    ) -> asyncio.Task[TurnCompletion]:
        rpc = controller(self.app) if rpc is None else rpc
        return self.connection.start(self.run(rpc))

    async def run(self, rpc: BoundDeclineTurnRpc) -> TurnCompletion:
        return await rpc.run_declining_turn(
            IDENTITY,
            self.selected,
            BEARER,
            prompt=PROMPT,
            deadline=self.deadline,
            stop=self.stop,
            observe=self.observe,
            on_waiting=self.waiting.set,
        )

    async def acknowledge_root(self) -> None:
        await prepare(self.connection, self.selected)
        await self.connection.send(ROOT_ACK)
        await self.waiting.wait()

    async def trailing_bytes(self) -> bytes:
        if not self.connection.writer.is_closing():
            self.connection.writer.write_eof()
        return await self.connection.peer_reader.read()


def owned_wire(
    connection: Wire,
    owner: BoundNativeLaunch,
    deadline: float,
    *,
    stream: NativeLaunch | None = None,
) -> DeclineWire:
    app = BoundAppTurn(
        NativeLaunch(connection.reader, connection.writer)
        if stream is None
        else stream,
        owner,
    )
    return DeclineWire(
        connection, app, replace(SELECTED, workspace=app.workspace), deadline
    )


class ReadBarrier:
    def __init__(self, reader: asyncio.StreamReader, *, ready_after: int = 0) -> None:
        self.reader = reader
        self._ready_after = ready_after
        self._buffered = b""
        self.held_size = 0
        self.armed = False
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()

    async def read(self, size: int, /) -> bytes:
        if self._buffered:
            data = self._buffered[:size]
            self._buffered = self._buffered[size:]
            return data
        data = await self.reader.read(size)
        if self.armed:
            self.armed = False
            if self._ready_after:
                combined = data + await self.reader.readexactly(
                    size + self._ready_after - len(data)
                )
                data, self._buffered = combined[:size], combined[size:]
            self.held_size = len(data)
            self.arrived.set()
            try:
                await self.release.wait()
            finally:
                self.finished.set()
        return data

    async def readline(self) -> bytes:
        return await self.reader.readline()


class DeclineWriteBarrier:
    def __init__(self, writer: asyncio.StreamWriter, *, broken: bool) -> None:
        self.writer = writer
        self.broken = broken
        self.writes: list[bytes] = []
        self.draining = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()

    def write(self, data: bytes, /) -> None:
        if b'"decision":"decline"' not in data:
            self.writer.write(data)
            return
        self.writes.append(data)
        if self.broken:
            endpoint = cast("socket.socket", self.writer.get_extra_info("socket"))
            endpoint.shutdown(socket.SHUT_WR)
            if os.write(endpoint.fileno(), data) != len(data):
                raise OSError("fixture decline write was partial")
        else:
            self.writer.write(data)

    async def drain(self) -> None:
        if not self.writes:
            await self.writer.drain()
            return
        self.draining.set()
        try:
            await self.release.wait()
            await self.writer.drain()
        finally:
            self.finished.set()
