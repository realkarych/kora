import asyncio
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from kora.plugins.harness.codex.personal import (
    PersonalTurnError,
    finish_gate,
    joined,
)
from kora.plugins.harness.codex.personal_closure import CodexClosure
from kora.protocols.harness import SessionResult
from kora.protocols.time import SystemClock
from kora.runner.processes import GatedProcess


def check_profile_file(source: Path, reason: str, *, private: bool = True) -> None:
    info = source.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & (0o077 if private else 0o033)
        or info.st_nlink != 1
    ):
        raise PersonalTurnError(reason)


async def run_gated_cli(
    gate: GatedProcess,
    *,
    payload: Callable[[], bytes],
    read: Callable[[asyncio.StreamReader], Awaitable[SessionResult]],
    deadline: float,
    stop: asyncio.Event,
    closure: CodexClosure | None,
    authorize: Callable[[], Awaitable[None]] | None = None,
    sent: Callable[[], None] | None = None,
) -> SessionResult:
    async def exchange() -> SessionResult:
        if stop.is_set():
            raise PersonalTurnError("turn_stop_before_start")
        data = payload()
        await gate.acknowledge()
        reader, stdin = gate.borrow_separate_stdio()
        with stdin:
            if stop.is_set():
                raise PersonalTurnError("turn_stop_before_start")
            if authorize is not None:
                await authorize()
                if stop.is_set():
                    raise PersonalTurnError("turn_stop_before_start")
            await asyncio.get_running_loop().sock_sendall(stdin, data)
        if sent is not None:
            sent()
        return await read(reader)

    registered = None
    finished = False
    try:
        registration = await gate.prepare()
        if closure is not None:
            registered = closure
            await joined(asyncio.to_thread(closure.register, registration))
        async with asyncio.timeout_at(deadline):
            work = asyncio.create_task(exchange())
            stopping = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    (work, stopping), return_when=asyncio.FIRST_COMPLETED
                )
                if stop.is_set() or not work.done():
                    raise PersonalTurnError("turn_stopped")
                finished = work.exception() is None
                return work.result()
            finally:
                work.cancel()
                stopping.cancel()
                await joined(asyncio.gather(work, stopping, return_exceptions=True))
    finally:
        await joined(
            finish_gate(gate, SystemClock(), registered, interrupted=not finished)
        )
