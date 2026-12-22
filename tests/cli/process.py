import asyncio
import os
import sys

from tests.support.observability import ProcessResult

PROCESS_DEADLINE_SECONDS = 60.0


async def stop_cli(
    launch: asyncio.Task[asyncio.subprocess.Process],
    communication: asyncio.Task[tuple[bytes, bytes]] | None,
) -> None:
    process = await launch
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    try:
        if communication is None:
            await process.communicate()
        else:
            await communication
    finally:
        await process.wait()


async def collect_cli(
    launch: asyncio.Task[asyncio.subprocess.Process],
    timeout: float,
    stdin: bytes | None = None,
) -> ProcessResult:
    communication: asyncio.Task[tuple[bytes, bytes]] | None = None
    try:
        process = await asyncio.shield(launch)
        communication = asyncio.create_task(process.communicate(stdin))
        async with asyncio.timeout(timeout):
            stdout, stderr = await asyncio.shield(communication)
    except BaseException as original:
        cleanup = asyncio.create_task(stop_cli(launch, communication))
        try:
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
        except BaseException as cleanup_error:
            if cleanup_error is original:
                raise
            raise original from cleanup_error
        raise
    assert process.returncode is not None
    return ProcessResult(process.returncode, stdout, stderr)


async def kora(
    arguments: list[str], environment: dict[str, str], *, stdin: bytes | None = None
) -> ProcessResult:
    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "kora",
            *arguments,
            env={"PATH": os.environ["PATH"], **environment},
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    )
    return await collect_cli(launch, PROCESS_DEADLINE_SECONDS, stdin)
