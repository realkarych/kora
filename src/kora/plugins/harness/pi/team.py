import asyncio
from collections.abc import Awaitable, Callable

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.personal import joined
from kora.plugins.harness.codex.personal_result import CodexUsageSink
from kora.plugins.harness.codex.team import TeamTurnRefused
from kora.plugins.harness.pi.personal_stream import read_pi_turn
from kora.protocols.harness import SessionResult


class _TeamUsage(CodexUsageSink):
    billing = "api_key"
    message = "pi-team-turn"


async def team_turn(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    prompt: str,
    schema: JsonObject,
    deadline: float,
    stop: asyncio.Event,
    confirm: Callable[[], bool],
    authorize: Callable[[], Awaitable[None]],
) -> SessionResult:
    payload = (
        b"Output JSON schema\n" + canonical_bytes(schema) + b"\n\n" + prompt.encode()
    )
    loop = asyncio.get_running_loop()

    def running() -> None:
        if (
            stop.is_set()
            or confirm() is not True
            or writer.is_closing()
            or reader.at_eof()
            or loop.time() >= deadline
        ):
            raise TeamTurnRefused()

    async def exchange() -> SessionResult:
        running()
        await authorize()
        running()
        writer.write(payload)
        await writer.drain()
        writer.write_eof()
        return await read_pi_turn(reader, _TeamUsage(), team=True)

    async with asyncio.timeout_at(deadline):
        work = asyncio.create_task(exchange())
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((work, stopping), return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set() or not work.done():
                raise TeamTurnRefused()
            return work.result()
        finally:
            work.cancel()
            stopping.cancel()
            await joined(asyncio.gather(work, stopping, return_exceptions=True))
