import asyncio
import os
import pwd
import re
import signal
import ssl
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from kora.plugins.publisher.live import (
    GITHUB,
    Exchange,
    ExchangeFactory,
    GhConfig,
    GhExchange,
)
from kora.protocols.publisher import PublisherRefused
from kora.protocols.secret_value import SecretScope, SecretValue

MAX_OUTPUT = 128
TOKEN = re.compile(rb"(gho_[a-zA-Z0-9]{36}|github_pat_[a-zA-Z0-9_]{82})\n?")


def _binary(path: Path) -> tuple[Path, int, int, int]:
    if not path.is_absolute() or path.name != "gh" or ".." in path.parts:
        raise PublisherRefused()
    try:
        binary = path.resolve(strict=True)
        info = binary.stat()
    except (OSError, ValueError, RuntimeError):
        raise PublisherRefused() from None
    if (
        binary.name != "gh"
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid not in (0, os.getuid())
        or info.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
        or not os.access(binary, os.X_OK)
    ):
        raise PublisherRefused()
    return binary, info.st_dev, info.st_ino, info.st_ctime_ns


async def _reap(process: asyncio.subprocess.Process) -> None:
    if process.stdout is not None:
        while await process.stdout.read(65536):
            continue
    await process.wait()


async def _close(process: asyncio.subprocess.Process) -> None:
    async with asyncio.timeout(2):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            await _reap(process)
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            raise
        await _reap(process)


async def _shutdown(launch: asyncio.Task[asyncio.subprocess.Process]) -> None:
    async def finish() -> None:
        try:
            process = await launch
        except OSError:
            return
        await _close(process)

    closing = asyncio.create_task(finish())
    interrupted = False
    while not closing.done():
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            interrupted = True
    closing.result()
    if interrupted:
        raise asyncio.CancelledError


async def _read_token(binary: Path, user: str, scope: SecretScope) -> SecretValue:
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        raise PublisherRefused() from None
    env = {
        "HOME": home,
        "PATH": "/usr/bin:/bin",
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
        "GH_TELEMETRY": "0",
        "NO_COLOR": "1",
    }
    launch = asyncio.create_task(
        asyncio.create_subprocess_exec(
            str(binary),
            "auth",
            "token",
            "--hostname",
            "github.com",
            "--user",
            user,
            cwd="/",
            env=env,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=MAX_OUTPUT + 1,
        )
    )
    try:
        process = await asyncio.shield(launch)
        if process.stdout is None:
            raise PublisherRefused()
        output = bytearray()
        while chunk := await process.stdout.read(MAX_OUTPUT + 1 - len(output)):
            output.extend(chunk)
            if len(output) > MAX_OUTPUT:
                raise PublisherRefused()
        status = await process.wait()
    except (asyncio.CancelledError, OSError, PublisherRefused):
        await _shutdown(launch)
        raise
    match = TOKEN.fullmatch(output)
    if status != 0 or match is None:
        raise PublisherRefused()
    return scope.admit(match[1].decode("ascii"))


def gh_exchange(config: GhConfig, exchange: ExchangeFactory) -> GhExchange:
    path = Path(config.executable)
    identity = _binary(path)

    @asynccontextmanager
    async def connect(
        tls: ssl.SSLContext, scope: SecretScope
    ) -> AsyncGenerator[Exchange]:
        if _binary(path) != identity:
            raise PublisherRefused()
        async with asyncio.timeout(5):
            token = await _read_token(identity[0], config.user, scope)
        async with exchange(GITHUB, tls, token) as host:
            yield host

    return connect
