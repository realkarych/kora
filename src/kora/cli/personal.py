import asyncio
import fcntl
import json
import os
import shlex
import shutil
import signal
import stat
import sys
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Literal
from uuid import uuid4

import httpx
import typer

from kora.cli.output import safe_text
from kora.client import ApiError, ClientError, KoraClient
from kora.client.personal import (
    CREDENTIALS,
    DATA,
    LOG,
    MANAGED,
    MANAGED_BINDING,
    RUNTIME,
    STATE_VARIABLE,
    PersonalRuntime,
    binding,
    personal_directory,
    personal_token,
    private_descriptor,
    read_runtime,
    security,
    state_locked,
    state_root,
    verify_service,
)
from kora.ir.json import parse_json_object


@dataclass(slots=True)
class ServiceProcess:
    pid: int
    returncode: int | None = None
    reaped: bool = False

    def exited(self) -> bool:
        if self.reaped:
            return True
        try:
            finished, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.reaped = True
            return True
        if not finished:
            return False
        self.returncode = os.waitstatus_to_exitcode(status)
        self.reaped = True
        return True

    def signal_group(self, number: signal.Signals) -> None:
        try:
            os.killpg(self.pid, number)
        except ProcessLookupError:
            os.kill(self.pid, number)


Launch = Callable[[Mapping[str, str], int, int | None, int], ServiceProcess]
SpawnAction = tuple[Literal[0], int, str, int, int] | tuple[Literal[2], int, int]
SERVICE_LAUNCHER = (
    "import os, sys\n"
    "os.closerange(3, max(map(int, os.listdir('/dev/fd'))) + 1)\n"
    "os.execv(sys.argv[1], sys.argv[1:])"
)
START_TIMEOUT = 20.0
STOP_TIMEOUT = 20.0
CONFIGURATION = 78
CODEX = "KORA_PERSONAL_CODEX"
PI = "KORA_PERSONAL_PI"
CREATE = os.O_CREAT | os.O_EXCL | os.O_WRONLY


class PersonalError(Exception):
    pass


def codex_path(environment: Mapping[str, str], option: str | None) -> str:
    selected = environment.get(CODEX) if option is None else option
    if selected is None:
        found = shutil.which("codex", path=environment.get("PATH", os.defpath))
        selected = os.path.realpath(found) if found else ""
    try:
        if (
            os.path.isabs(selected)
            and stat.S_ISREG(os.lstat(selected).st_mode)
            and os.access(selected, os.X_OK)
        ):
            return selected
    except OSError:
        pass
    raise PersonalError(
        "Codex executable unavailable. Install Codex or pass --codex with the "
        "absolute path to the native executable (resolve symlinks with realpath)."
    )


def _publish(root: int, runtime: PersonalRuntime) -> None:
    name = f".runtime-{uuid4().hex}"
    with private_descriptor(name, parent=root, flags=CREATE) as fd:
        try:
            body = runtime.model_dump_json().encode("ascii")
            if os.write(fd, body) != len(body):
                raise OSError("Incomplete runtime write")
            os.fsync(fd)
            os.replace(name, RUNTIME, src_dir_fd=root, dst_dir_fd=root)
        finally:
            try:
                os.unlink(name, dir_fd=root)
            except FileNotFoundError:
                pass


def _check_service(root: int, service: PersonalRuntime) -> None:
    try:
        verify_service(root, service)
    except (ValueError, OSError):
        raise PersonalError("Cannot verify the personal service process.") from None


async def _verify(root: int, service: PersonalRuntime) -> None:
    _check_service(root, service)
    async with asyncio.timeout(3):
        async with httpx.AsyncClient(trust_env=False) as http:
            async with http.stream("GET", service.url + "/healthz") as response:
                if response.status_code != 200:
                    raise PersonalError("Personal API health check failed.")
        async with KoraClient(
            service.url,
            personal_token(root),
            _check_connection=partial(_check_service, root, service),
        ) as client:
            session = await client.get_current_session()
            if not any(
                item.name == service.namespace for item in session.response.items
            ):
                raise PersonalError("Personal namespace unavailable.")
    _check_service(root, service)


async def _existing(root: int) -> PersonalRuntime | None:
    try:
        runtime = read_runtime(root)
    except FileNotFoundError:
        return None
    if not state_locked(root):
        os.unlink(RUNTIME, dir_fd=root)
        return None
    await _verify(root, runtime)
    return runtime


async def _stop(root: int, service: PersonalRuntime) -> None:
    verify_service(root, service, stop=True)
    try:
        async with asyncio.timeout(STOP_TIMEOUT):
            while security().identify(service.pid) == service.identity or state_locked(
                root
            ):
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise PersonalError("Shutdown is unconfirmed. Retry kora down.") from None
    os.unlink(RUNTIME, dir_fd=root)


async def _reap(child: ServiceProcess, timeout: float) -> None:
    async with asyncio.timeout(timeout):
        while not child.exited():
            await asyncio.sleep(0.05)


async def _terminate(child: ServiceProcess, root: int, *, issuing: bool) -> None:
    if child.exited():
        return
    try:
        if issuing:
            os.kill(child.pid, signal.SIGTERM)
        else:
            child.signal_group(signal.SIGTERM)
        await _reap(child, STOP_TIMEOUT)
    except TimeoutError:
        if issuing:
            try:
                personal_token(root)
            except (ValueError, OSError):
                raise PersonalError(
                    "Shutdown pending first credential publication. "
                    "Keep the state directory intact."
                ) from None
        if not child.exited():
            try:
                child.signal_group(signal.SIGKILL)
            except ProcessLookupError:
                pass
        await _reap(child, 5)
    except ProcessLookupError:
        await _reap(child, 5)


async def _bound_port(log: int, child: ServiceProcess) -> int:
    deadline = asyncio.get_running_loop().time() + START_TIMEOUT
    offset = 0
    while asyncio.get_running_loop().time() < deadline:
        batch = os.pread(log, 65536, offset)
        for line in batch.split(b"\n")[:-1]:
            offset += len(line) + 1
            try:
                record = parse_json_object(json.loads(line))
            except (ValueError, RecursionError):
                continue
            if record.get("event") == "api.serving_bound":
                port: object = record.get("port")
                if type(port) is int and 1 <= port <= 65535:
                    return port
        if child.exited():
            raise PersonalError(
                "Personal API startup failed. Check the macOS personal installation, "
                "native agent version, state directory and port."
            )
        await asyncio.sleep(0.05)
    raise PersonalError("Timed out starting the personal API.")


def spawn_service(
    arguments: list[str],
    environment: Mapping[str, str],
    output: int | None,
    log: int,
) -> ServiceProcess:
    actions: list[SpawnAction] = [
        (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
        (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0)
        if output is None
        else (os.POSIX_SPAWN_DUP2, output, 1),
        (os.POSIX_SPAWN_DUP2, log, 2),
    ]
    pid = os.posix_spawn(
        sys.executable,
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            SERVICE_LAUNCHER,
            sys.executable,
            *arguments,
        ],
        environment,
        file_actions=actions,
    )
    return ServiceProcess(pid)


def _launch(
    environment: Mapping[str, str], port: int, output: int | None, log: int
) -> ServiceProcess:
    return spawn_service(
        ["-I", "-m", "kora", "api", "--port", str(port)], environment, output, log
    )


async def _start(
    root: int,
    directory: Path,
    environment: Mapping[str, str],
    port: int,
    codex: str | None,
    launch: Launch,
) -> PersonalRuntime:
    if state_locked(root):
        raise PersonalError("The state directory is in use by another service.")
    variables = {
        key: environment[key]
        for key in ("HOME", "PATH", "TMPDIR", "LANG")
        if key in environment
    }
    if PI in environment:
        variables[PI] = environment[PI]
    else:
        variables[CODEX] = codex_path(environment, codex)
    variables[MANAGED] = str(directory)
    with ExitStack() as files:
        data = files.enter_context(
            private_descriptor(DATA, parent=root, directory=True)
        )
        log = files.enter_context(
            private_descriptor(LOG, parent=root, flags=os.O_CREAT | os.O_RDWR)
        )
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(log, 0)
        variables[MANAGED_BINDING] = binding(root, data, log).hex()
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            files.callback(signal.signal, signal.SIGCHLD, signal.SIG_IGN)
        try:
            personal_token(root)
        except FileNotFoundError:
            output = files.enter_context(
                private_descriptor(CREDENTIALS, parent=root, flags=CREATE)
            )
        else:
            output = None
        ready = False
        child = None
        try:
            child = launch(variables, port, output, log)
            try:
                bound = await _bound_port(log, child)
            except PersonalError:
                if PI not in variables:
                    raise
                raise PersonalError(
                    "Pi startup failed. Check the native Pi 1.10.0 binary "
                    "(KORA_PERSONAL_PI), macOS installation, state and port."
                ) from None
            identity = security().identify(child.pid)
            if identity is None or port not in (0, bound):
                raise PersonalError("Cannot verify the personal API listener.")
            service = PersonalRuntime(
                url=f"http://127.0.0.1:{bound}",
                pid=child.pid,
                pgid=child.pid,
                harness="pi" if PI in variables else "codex",
                identity=identity,
            )
            await _verify(root, service)
            _publish(root, service)
            ready = True
            return service
        finally:
            if not ready:
                if child is not None:
                    cleanup = asyncio.create_task(
                        _terminate(child, root, issuing=output is not None)
                    )
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            continue
                    cleanup.result()
                if output is not None and os.fstat(output).st_size == 0:
                    os.unlink(CREDENTIALS, dir_fd=root)


async def _manage(
    environment: Mapping[str, str],
    directory: Path,
    port: int | None,
    codex: str | None,
    launch: Launch,
) -> tuple[PersonalRuntime | None, bool]:
    if port is None and not directory.exists():
        return None, False
    with state_root(directory, create=port is not None) as root:
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if port is not None:
            try:
                os.mkdir(DATA, mode=0o700, dir_fd=root)
            except FileExistsError:
                pass
        service = await _existing(root)
        if port is None:
            if service is not None:
                await _stop(root, service)
            return None, service is not None
        if service is not None:
            if service.harness != ("pi" if PI in environment else "codex"):
                raise PersonalError(
                    "Run kora down first or choose another --state-dir."
                )
            return service, False
        return await _start(root, directory, environment, port, codex, launch), True


async def _lifecycle(
    environment: Mapping[str, str],
    directory: Path,
    port: int | None,
    codex: str | None,
    launch: Launch,
) -> tuple[PersonalRuntime | None, bool]:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(_manage(environment, directory, port, codex, launch))
    interrupted = 0

    def interrupt(number: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = number
            loop.call_soon_threadsafe(task.cancel)

    previous = {
        number: signal.signal(number, interrupt)
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    try:
        return await task
    except asyncio.CancelledError:
        if not interrupted:
            raise
        raise typer.Exit(128 + interrupted) from None
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def personal_command(
    environment: Mapping[str, str],
    as_json: bool,
    *,
    port: int | None = None,
    codex: str | None = None,
    pi: bool = False,
    launch: Launch = _launch,
) -> None:
    try:
        directory = personal_directory(environment)
        if port is not None and (pi or PI in environment):
            if codex is not None or CODEX in environment:
                raise PersonalError("Select only one personal harness, Pi or Codex.")
            if PI not in environment:
                home = Path(environment.get("HOME", ""))
                environment = {
                    **environment,
                    PI: str(home / ".local/share/kora/pi/1.10.0/pi"),
                }
        service, changed = asyncio.run(
            _lifecycle(environment, directory, port, codex, launch)
        )
    except PersonalError as error:
        typer.echo(f"kora: {error}", err=True)
        raise typer.Exit(CONFIGURATION) from None
    except (ApiError, ClientError, httpx.HTTPError, TimeoutError):
        typer.echo("kora: could not verify the personal API session.", err=True)
        raise typer.Exit(CONFIGURATION) from None
    except (OSError, ValueError):
        typer.echo(
            f"kora: check HOME or {STATE_VARIABLE}, private state permissions "
            "(0700 directories, 0600 files) and service ownership.",
            err=True,
        )
        raise typer.Exit(CONFIGURATION) from None
    info: dict[str, object] = {"state_dir": str(directory)}
    if service is None:
        info["stopped"] = changed
        action = "Stopped" if changed else "Already stopped"
        message = f"{action}. State preserved in {safe_text(str(directory))}."
    else:
        info.update(
            url=service.url, namespace="default", pid=service.pid, started=changed
        )
        action = "Started" if changed else "Already running"
        option = ""
        if STATE_VARIABLE in environment:
            option = f" --state-dir {safe_text(shlex.quote(str(directory)))}"
        message = (
            f"{action} at {service.url} (namespace default)\n"
            f"State directory {safe_text(str(directory))}\n"
            f"Run a graph with kora run graph.py{option} --param KEY=JSON.\n"
            f"Stop the service with kora down{option}."
        )
    typer.echo(json.dumps(info) if as_json else message)
