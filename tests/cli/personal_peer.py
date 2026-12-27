import asyncio
import fcntl
import json
import os
import signal
import socket
import sys
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryFile

import typer

from kora.__main__ import personal_access
from kora.cli.personal import ServiceProcess, personal_command, spawn_service
from kora.cli.personal_service import ControlStatus, managed_service
from kora.client.personal import (
    MANAGED,
    MANAGED_BINDING,
    PersonalRuntime,
    binding,
    control_directory,
    personal_security,
    security,
    state_root,
)


def launch(
    environment: Mapping[str, str],
    port: int,
    output: int | None,
    log: int,
) -> ServiceProcess:
    assert port == 0
    if sys.argv[1] == "demo-claude":
        assert environment["KORA_PERSONAL_CLAUDE"] == os.path.realpath(sys.executable)
        assert "KORA_PERSONAL_CODEX" not in environment
        assert "KORA_PERSONAL_PI" not in environment
    elif sys.argv[1] in {"pi", "demo-pi"}:
        assert environment["KORA_PERSONAL_PI"] == os.path.realpath(sys.executable)
        assert "KORA_PERSONAL_CODEX" not in environment
    else:
        assert environment["KORA_PERSONAL_CODEX"] == os.path.realpath(sys.executable)
    if sys.argv[1] == "fail-ignored":
        return spawn_service(
            ["-I", "-c", "raise SystemExit(1)"], environment, output, log
        )
    extra: list[str] = []
    if sys.argv[1] == "bootstrap":
        extra = [str(os.getpid()), sys.argv[2]]
    elif sys.argv[1].startswith("swap-"):
        extra = [sys.argv[1]]
    elif sys.argv[1] in {"demo", "demo-pi", "demo-claude"}:
        extra = ["demo"]
    return spawn_service(
        ["-m", "tests.cli.personal_peer", "api", environment[MANAGED], *extra],
        environment,
        output,
        log,
    )


def swap_data(data: Path) -> None:
    data.rename(data.with_name("original"))
    data.mkdir(mode=0o700)


def swap_at_lock(data: Path) -> None:
    expected = data.stat()

    def swap(name: str, arguments: tuple[object, ...]) -> None:
        if (
            name == "fcntl.flock"
            and isinstance(arguments[0], int)
            and os.path.samestat(os.fstat(arguments[0]), expected)
        ):
            swap_data(data)

    sys.addaudithook(swap)


def swap_during_bootstrap(directory: Path, *, after_commit: bool) -> None:
    from kora.api.exchange import COMPONENT
    from kora.conformance.capture import captured
    from kora.observability import LoggingSettings
    from kora.protocols.time import SystemClock
    from kora.standalone._startup import StartupRefused, own_personal_state

    data = directory / ".kora-data"
    clock = SystemClock()

    def swap(name: str, arguments: tuple[object, ...]) -> None:
        if name != "open" or arguments[0] != data.name:
            return
        if not after_commit:
            if (data / "kora.db-shm").exists():
                swap_data(data)
        elif (data / "kora.db").exists():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                swap_data(data)

    with captured(COMPONENT, LoggingSettings(), "recorded", clock.now) as capture:
        sys.addaudithook(swap)
        try:
            with own_personal_state(
                directory,
                clock,
                capture.diagnostics,
                sys.stdout,
                managed_binding=os.environ[MANAGED_BINDING],
            ):
                raise AssertionError("swapped state accepted")
        except StartupRefused:
            if after_commit:
                assert os.fstat(1).st_size > 0
                sys.stderr.write("refused after credential flush\n")
            else:
                assert os.fstat(1).st_size == 0
                sys.stderr.write("refused after schema read\n")


async def serve(directory: Path, status: ControlStatus) -> None:
    from kora.api.exchange import COMPONENT
    from kora.api.graph_deployment_worker import DeploymentPreparer
    from kora.conformance.capture import captured
    from kora.db.bootstrap import publish
    from kora.db.connection import Database
    from kora.observability import LoggingSettings
    from kora.observability.signals import own_signal_wakeup
    from kora.standalone._startup import (
        personal_state_lock,
        prepare_database,
        prepare_directory,
    )
    from tests.api.personal_mcp import running_worker
    from tests.api.test_report_scenario import recorded_service
    from tests.cel_eval.isolated import isolated_owner
    from tests.client.support import running_app
    from tests.plugins.authentication.support import AuthorityClock
    from tests.support.output_bindings import publication_binding
    from tests.support.parameter_bindings import parameter_binding

    assert os.getpid() == os.getpgrp() == os.getsid(0)
    assert Path.cwd() == directory
    clock = AuthorityClock()
    interrupt = len(sys.argv) == 5
    with personal_state_lock(directory, os.environ[MANAGED_BINDING]) as data:
        settings, exists = prepare_directory(directory, owner=data)
        if sys.argv[3:] == ["swap-before-sqlite"]:
            swap_data(directory / ".kora-data")
        issued = await prepare_database(settings, exists, clock, owner=data)
        if interrupt:
            parent = int(sys.argv[3])
            assert os.getppid() == parent
            assert issued.cli_credential is not None
            assert issued.mcp_credential is not None
            assert os.fstat(1).st_size == 0
            with own_signal_wakeup(asyncio.get_running_loop()):
                os.kill(parent, int(sys.argv[4]))
                assert await asyncio.to_thread(status.stopping.wait, 10)
        publish(issued, sys.stdout)
        sys.stdout.flush()
        if len(sys.argv) == 4 and sys.argv[3] != "demo":
            return
        if interrupt:
            drained = asyncio.Event()
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, drained.set)
            await asyncio.wait_for(drained.wait(), 10)
            return
        with (
            captured(COMPONENT, LoggingSettings(), "recorded", clock.now) as capture,
            isolated_owner() as owner,
        ):
            database = Database(settings, observe_sqlite_serving=True)
            try:
                answers = ['{"owner":"docs"}', '{"owner":"engineering"}']
                if sys.argv[3:] == ["demo"]:
                    answers = [
                        '{"M1":"delivery","M2":"billing","M3":"billing","M4":"delivery"}'
                    ] * 2
                service = recorded_service(
                    directory,
                    database,
                    clock,
                    capture,
                    answers,
                    [],
                    asyncio.Queue(),
                    harness="claude"
                    if "KORA_PERSONAL_CLAUDE" in os.environ
                    else "pi"
                    if "KORA_PERSONAL_PI" in os.environ
                    else "codex",
                )
                await service.recover()
                async with (
                    DeploymentPreparer(
                        clock,
                        owner,
                        parameter_binding=parameter_binding(),
                        binding=publication_binding(),
                    ) as preparer,
                    running_app(service.application(preparer)) as url,
                    running_worker(service),
                ):
                    stop = asyncio.Event()
                    asyncio.get_running_loop().add_signal_handler(
                        signal.SIGTERM, stop.set
                    )
                    record = {
                        "event": "api.serving_bound",
                        "port": int(url.rsplit(":", 1)[1]),
                    }
                    sys.stderr.write(json.dumps(record) + "\n")
                    await stop.wait()
            finally:
                await database.close_sqlite_serving()


def inspectable(root: Path) -> None:
    identity = security().identify(os.getpid())
    assert identity is not None
    data = os.open(root / ".kora-data", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(data, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with state_root(root) as directory:
            expected = binding(directory, data, 2).hex()
        with socket.socket() as endpoint, managed_service(root, expected) as status:
            endpoint.bind(("127.0.0.1", 0))
            endpoint.listen()
            runtime = PersonalRuntime(
                url=f"http://127.0.0.1:{endpoint.getsockname()[1]}",
                pid=identity.pid,
                pgid=identity.pid,
                identity=identity,
            )
            stopped = threading.Event()
            if sys.argv[1] == "pressure":
                from tests.api.serving_lifecycle_child import exhaust_descriptors

                signal.signal(signal.SIGTERM, lambda number, frame: stopped.set())
                path = control_directory(identity) / "control"
                with socket.socket(socket.AF_UNIX) as probe, ExitStack() as release:
                    exhaust_descriptors(release)
                    probe.connect(str(path))
                    assert status.backoff.wait(5)
            sys.stdout.write(runtime.model_dump_json() + "\n")
            sys.stdout.flush()
            if sys.argv[1] == "pressure":
                assert stopped.wait(5)
            else:
                sys.stdin.read(1)
    finally:
        os.close(data)


def interrupt_start(number: int) -> None:
    child: ServiceProcess | None = None

    def starting(
        environment: Mapping[str, str],
        port: int,
        output: int | None,
        log: int,
    ) -> ServiceProcess:
        nonlocal child
        read, write = os.pipe()
        with os.fdopen(read, "rb") as ready:
            try:
                child = spawn_service(
                    [
                        "-I",
                        "-c",
                        "import signal; print('started', flush=True); signal.pause()",
                    ],
                    environment,
                    write,
                    log,
                )
            finally:
                os.close(write)
            assert ready.readline() == b"started\n"
        signal.raise_signal(number)
        return child

    try:
        personal_command(
            os.environ,
            True,
            port=0,
            codex=os.path.realpath(sys.executable),
            launch=starting,
        )
    finally:
        assert child is not None
        assert child.returncode == -signal.SIGTERM
        sys.stdout.write("reaped\n")
        sys.stdout.flush()


def late_descriptor() -> None:
    with (
        ThreadPoolExecutor(max_workers=1) as worker,
        TemporaryFile(buffering=0) as target,
    ):
        fd = target.fileno()

        def inherit(name: str, arguments: tuple[object, ...]) -> None:
            if name == "os.posix_spawn":
                worker.submit(os.dup2, 1, fd).result(timeout=5)

        sys.addaudithook(inherit)
        child = spawn_service(
            [
                "-I",
                "-c",
                "import os, sys; print(os.path.exists('/dev/fd/' + sys.argv[1]))",
                str(fd),
            ],
            {},
            1,
            2,
        )
        _, status = os.waitpid(child.pid, 0)

        assert os.path.sameopenfile(1, fd)
        assert os.get_inheritable(fd)
        assert os.waitstatus_to_exitcode(status) == 0
        assert child.exited()


if __name__ == "__main__":
    with personal_security(personal_access()):
        if sys.argv[1] == "late-fd":
            late_descriptor()
        elif sys.argv[1] in ("inspect", "pressure"):
            inspectable(Path(sys.argv[2]))
        elif sys.argv[1] == "api":
            root = Path(sys.argv[2])
            data = root / ".kora-data"
            if sys.argv[3:] == ["swap-root"]:
                moved = root.rename(root.with_name("original"))
                root.mkdir(mode=0o700)
                (moved / data.name).rename(data)
            elif sys.argv[3:] == ["swap-data"]:
                swap_data(data)
            with managed_service(root, os.environ[MANAGED_BINDING]) as state:
                if sys.argv[3:] == ["swap-before-lock"]:
                    swap_data(data)
                elif sys.argv[3:] == ["swap-at-lock"]:
                    swap_at_lock(data)
                if sys.argv[3:] in (["swap-after-schema"], ["swap-after-commit"]):
                    swap_during_bootstrap(
                        root, after_commit=sys.argv[3] == "swap-after-commit"
                    )
                else:
                    asyncio.run(serve(root, state))
        else:
            ignored = sys.argv[1] in {"fail-ignored", "retry-ignored"}
            if ignored:
                signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            try:
                if sys.argv[1] == "interrupt":
                    interrupt_start(int(sys.argv[2]))
                elif sys.argv[1] == "demo-claude":
                    profile = {
                        **os.environ,
                        "KORA_PERSONAL_CLAUDE": os.path.realpath(sys.executable),
                    }
                    personal_command(profile, True, port=0, claude=True, launch=launch)
                elif sys.argv[1] in {"pi", "demo-pi"}:
                    profile = {
                        **os.environ,
                        "KORA_PERSONAL_PI": os.path.realpath(sys.executable),
                    }
                    personal_command(profile, True, port=0, pi=True, launch=launch)
                else:
                    personal_command(
                        os.environ,
                        True,
                        port=0,
                        codex=os.path.realpath(sys.executable),
                        launch=launch,
                    )
            except typer.Exit as error:
                sys.exit(error.exit_code)
            finally:
                if ignored:
                    assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN
