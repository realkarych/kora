import asyncio
import fcntl
import json
import os
import signal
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

from kora.cli.doctor import CheckName, CheckResult, capability_checks
from kora.cli.first_use import (
    CONFLICT,
    EXECUTABLE_ISSUES,
    PLATFORM_HINT,
    REMOTE_HINT,
    VARIABLES,
    Harness,
    local_only,
    select_harness,
)
from kora.cli.output import invalid_argument, safe_text
from kora.cli.wait import state_option
from kora.client import ApiError, ClientError, KoraClient
from kora.client.personal import (
    AGENT_HINTS,
    CREDENTIALS,
    DATA,
    LOG,
    MANAGED,
    MANAGED_BINDING,
    PRIMARY,
    REPOSITORIES,
    RUNTIME,
    STATE_VARIABLE,
    PersonalRuntime,
    binding,
    personal_directory,
    personal_token,
    private_descriptor,
    read_runtime,
    repository_settings,
    security,
    state_locked,
    state_root,
    supported_platform,
    verify_service,
)
from kora.client.personal import PersonalStartupRefusal as Refusal
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import unique_object
from kora.observability.catalog import SCHEMA_VERSION
from kora.protocols.personal_capabilities import (
    NO_REQUIREMENTS,
    CapabilityProbe,
    CapabilityRequirements,
)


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
LOG_LIMIT = 65536
LOG_HINT = (
    f"Check the private {LOG} in the selected state directory before retrying. "
    "The next start replaces it. Use --state-dir, KORA_STATE_DIR or the default "
    "$HOME/.local/share/kora/personal."
)
CREATE = os.O_CREAT | os.O_EXCL | os.O_WRONLY


class PersonalError(Exception):
    pass


def _startup_hint(reason: Refusal | None, *, harness: Harness) -> str:
    if reason is not None and reason in AGENT_HINTS:
        return AGENT_HINTS[reason]
    if reason is Refusal.DATABASE_UPGRADE_REQUIRED:
        return (
            "The database schema is not current. Stop all writers and back up "
            "the database and artifact store together. From the original state "
            "directory, use the new installation to run\n"
            "test -f .kora-data/kora.db && "
            'KORA_DATABASE_URL="sqlite+aiosqlite:///.kora-data/kora.db" '
            "kora db upgrade"
        )
    if reason is Refusal.UNSUPPORTED_PLATFORM:
        return PLATFORM_HINT
    if reason is Refusal.INSTALLATION_REFUSED:
        return (
            "The personal installation could not be verified. Reinstall Kora "
            "from a trusted personal distribution and run kora doctor --personal."
        )
    if (
        reason is not None
        and reason in EXECUTABLE_ISSUES
        and reason is not Refusal.OS_ERROR
    ):
        return harness.hint(reason)
    return ""


def _executable(environment: Mapping[str, str], harness: Harness) -> str:
    selected = harness.discover(environment)
    if isinstance(selected, Refusal):
        raise PersonalError(harness.hint(selected))
    return selected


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


async def _service_check(
    environment: Mapping[str, str],
) -> tuple[CheckResult, PersonalRuntime | None]:
    name = CheckName.SERVICE
    if not local_only(environment):
        return CheckResult.failed(
            name, "remote_configuration", detail=REMOTE_HINT
        ), None
    try:
        directory = personal_directory(environment)
        with state_root(directory) as root:
            service = read_runtime(root)
            try:
                await _verify(root, service)
            except (
                PersonalError,
                ApiError,
                ClientError,
                httpx.HTTPError,
                TimeoutError,
                OSError,
            ):
                return CheckResult.failed(
                    name,
                    "unverified",
                    detail="Check service ownership and the private service.log.",
                ), None
    except FileNotFoundError:
        return CheckResult.failed(
            name, "stopped", detail="Start the personal service with kora setup."
        ), None
    except (OSError, ValueError):
        return CheckResult.failed(
            name,
            "unsafe_profile",
            detail="Check HOME, KORA_STATE_DIR, 0700 directories and 0600 files.",
        ), None
    return CheckResult.passed(
        name, f"Local Kora API connection verified ({service.harness})."
    ), service


async def personal_checks(
    environment: Mapping[str, str],
    codex: str | None,
    pi: bool,
    claude: bool = False,
    *,
    probe: CapabilityProbe | None = None,
    requirements: CapabilityRequirements = NO_REQUIREMENTS,
) -> tuple[CheckResult, ...]:
    service, active = await _service_check(environment)
    harness = select_harness(
        environment, codex, pi, claude, default=active.harness if active else None
    )
    if harness is None:
        return CheckResult.failed(
            CheckName.HARNESS, "conflicting_selectors", detail=CONFLICT
        ), service
    if active is not None and active.harness != harness.name:
        service = CheckResult.failed(
            CheckName.SERVICE,
            "harness_mismatch",
            detail=f"{active.harness} is running. Use kora down before switching.",
        )
    executable = await asyncio.to_thread(harness.discover, environment)
    if isinstance(executable, Refusal):
        binary = CheckResult.failed(
            CheckName.HARNESS,
            executable.value,
            harness.name,
            detail=harness.hint(executable),
        )
    else:
        binary = CheckResult.passed(
            CheckName.HARNESS, f"Executable found. {harness.login}", harness.name
        )
    checks = await capability_checks(harness.name, environment, probe, requirements)
    return binary, service, *checks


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


def _log_record(line: bytes) -> JsonObject | None:
    try:
        return parse_json_object(
            json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
        )
    except (ValueError, RecursionError):
        return None


def _startup_refusal(log: int) -> Refusal | None:
    payload = os.pread(log, LOG_LIMIT + 1, 0)
    if len(payload) > LOG_LIMIT or not payload.endswith(b"\n"):
        return None
    lines = payload[:-1].split(b"\n")
    if len(lines) < 2:
        return None
    refusal = _log_record(lines[-2])
    final = _log_record(lines[-1])
    if refusal is None or final is None:
        return None
    for record in (refusal, final):
        version = record.get("schema_version")
        if type(version) is not int or version != SCHEMA_VERSION:
            return None
    instance = refusal.get("instance_id")
    reason = refusal.get("reason")
    if (
        not isinstance(instance, str)
        or not instance
        or not isinstance(reason, str)
        or refusal.get("component") != "standalone"
        or refusal.get("event") != "standalone.personal_startup_refused"
        or refusal.get("level") != "ERROR"
        or final.get("instance_id") != instance
        or final.get("component") != "api"
        or final.get("event") != "api.serving_refused"
        or final.get("level") != "ERROR"
        or final.get("reason") != "worker_configuration"
    ):
        return None
    for line in lines[:-2]:
        record = _log_record(line)
        if (
            record is None
            or record.get("instance_id") != instance
            or record.get("level") not in ("DEBUG", "INFO", "WARNING")
        ):
            return None
    try:
        return Refusal(reason)
    except ValueError:
        return None


def _bind_failed(log: int) -> bool:
    payload = os.pread(log, LOG_LIMIT + 1, 0)
    if len(payload) > LOG_LIMIT or not payload.endswith(b"\n"):
        return False
    final = _log_record(payload[:-1].rsplit(b"\n", 1)[-1])
    return (
        final is not None
        and final.get("schema_version") == SCHEMA_VERSION
        and final.get("component") == "api"
        and final.get("event") == "api.serving_refused"
        and final.get("level") == "ERROR"
        and final.get("reason") == "bind_failed"
    )


async def _bound_port(
    log: int, child: ServiceProcess, *, harness: Harness, requested: int
) -> int:
    deadline = asyncio.get_running_loop().time() + START_TIMEOUT
    offset = 0
    while asyncio.get_running_loop().time() < deadline:
        if child.exited():
            if requested and child.returncode == 70 and _bind_failed(log):
                raise PersonalError(
                    f"Cannot bind 127.0.0.1:{requested}. The port may be in use. "
                    f"Try --port 0. {LOG_HINT}"
                )
            reason = (
                _startup_refusal(log) if child.returncode == CONFIGURATION else None
            )
            hint = _startup_hint(reason, harness=harness)
            message = "Personal API startup failed."
            if hint:
                message += f" {hint}"
            raise PersonalError(f"{message}\n{LOG_HINT}")
        batch = os.pread(log, LOG_LIMIT, offset)
        for line in batch.split(b"\n")[:-1]:
            offset += len(line) + 1
            record = _log_record(line)
            if record is not None and record.get("event") == "api.serving_bound":
                port: object = record.get("port")
                if type(port) is int and 1 <= port <= 65535:
                    return port
        await asyncio.sleep(0.05)
    raise PersonalError(f"Timed out starting the personal API. {LOG_HINT}")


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
    harness: Harness,
    launch: Launch,
) -> PersonalRuntime:
    if state_locked(root):
        raise PersonalError("The state directory is in use by another service.")
    variables = {
        key: environment[key]
        for key in (
            "HOME",
            "PATH",
            "TMPDIR",
            "LANG",
            "KORA_WORKTREES_DIR",
            "KORA_MEDIA_ROOT",
            "KORA_PERSONAL_JUDGE",
            "KORA_PERSONAL_PUBLISHERS",
            "KORA_JUDGE_CONFIG",
            *VARIABLES.values(),
        )
        if key in environment
    }
    settings = repository_settings(environment)
    if settings is not None:
        if settings and not settings.lstrip().startswith("{"):
            settings = os.pathsep.join(
                str(Path(part.strip()).absolute())
                if part.strip() and not part.strip().startswith("~/")
                else part.strip()
                for part in settings.replace(",", os.pathsep).split(os.pathsep)
            )
        variables[REPOSITORIES] = settings
    variables[VARIABLES[harness.name]] = _executable(environment, harness)
    variables[PRIMARY] = harness.name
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
            bound = await _bound_port(log, child, harness=harness, requested=port)
            identity = security().identify(child.pid)
            if identity is None or port not in (0, bound):
                raise PersonalError("Cannot verify the personal API listener.")
            service = PersonalRuntime(
                url=f"http://127.0.0.1:{bound}",
                pid=child.pid,
                pgid=child.pid,
                harness=harness.name,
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
    harness: Harness,
    launch: Launch,
) -> tuple[PersonalRuntime | None, bool]:
    if port is None and not directory.exists():
        return None, False
    with state_root(directory, create=port is not None) as root:
        try:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PersonalError(
                "Another setup, up or down operation is using this state directory. "
                "Retry when it finishes."
            ) from None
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
            if not harness.automatic and service.harness != harness.name:
                requested = harness.name.title()
                active = service.harness.title()
                raise PersonalError(
                    f"Requested {requested}, but {active} is already running. "
                    "Run kora down for this state directory first or choose "
                    "another --state-dir and port."
                )
            return service, False
        return await _start(root, directory, environment, port, harness, launch), True


async def _lifecycle(
    environment: Mapping[str, str],
    directory: Path,
    port: int | None,
    harness: Harness,
    launch: Launch,
) -> tuple[PersonalRuntime | None, bool]:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(_manage(environment, directory, port, harness, launch))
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
    claude: bool = False,
    launch: Launch = _launch,
    setup: bool = False,
    quiet: bool = False,
) -> None:
    try:
        harness = (
            select_harness(environment, codex, pi, claude)
            if port is not None
            else Harness("codex")
        )
        if harness is None:
            raise PersonalError(CONFLICT)
        if port is not None:
            environment = {
                **environment,
                **{
                    variable: _executable(
                        environment, Harness(name, environment[variable])
                    )
                    for name, variable in VARIABLES.items()
                    if name != harness.name and variable in environment
                },
            }
        if setup:
            if not local_only(environment):
                raise PersonalError(REMOTE_HINT)
            if not supported_platform():
                raise PersonalError(PLATFORM_HINT)
        directory = personal_directory(environment)
        service, changed = asyncio.run(
            _lifecycle(environment, directory, port, harness, launch)
        )
    except PersonalError as error:
        invalid_argument(str(error), as_json, exit_code=CONFIGURATION)
    except (ApiError, ClientError, httpx.HTTPError, TimeoutError):
        invalid_argument(
            "could not verify the personal API session.",
            as_json,
            exit_code=CONFIGURATION,
        )
    except (OSError, ValueError):
        invalid_argument(
            f"check HOME or {STATE_VARIABLE}, private state permissions "
            "(0700 directories, 0600 files) and service ownership.",
            as_json,
            exit_code=CONFIGURATION,
        )
    if quiet:
        return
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
        option = state_option(directory) if STATE_VARIABLE in environment else ""
        message = (
            f"{action} at {service.url} (namespace default)\n"
            f"State directory {safe_text(str(directory))}\n"
            f"Run a graph with kora run graph.py{option} --param KEY=JSON.\n"
            f"Stop the service with kora down{option}."
        )
        if setup:
            info.update(harness=service.harness)
            harness = Harness(service.harness)
            message += (
                f"\n{harness.name.title()}. {harness.login}\n"
                f"Preview sample inputs with kora demo{option}. "
                "No agent run was requested."
            )
    typer.echo(json.dumps(info) if as_json else message)
