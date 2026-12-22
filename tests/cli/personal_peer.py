import asyncio
import fcntl
import json
import os
import signal
import socket
import sys
from collections.abc import Mapping
from pathlib import Path

from kora.__main__ import personal_access
from kora.cli.personal import personal_command
from kora.cli.personal_service import managed_service
from kora.client.personal import PersonalRuntime, personal_security, security


async def launch(
    directory: Path,
    environment: Mapping[str, str],
    port: int,
    output: int,
    log: int,
) -> asyncio.subprocess.Process:
    assert port == 0
    assert environment["KORA_PERSONAL_CODEX"] == os.path.realpath(sys.executable)
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.cli.personal_peer",
        "api",
        str(directory),
        env=environment,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=output,
        stderr=log,
        start_new_session=True,
    )


async def serve(directory: Path) -> None:
    from kora.api.exchange import COMPONENT
    from kora.api.graph_deployment_worker import DeploymentPreparer
    from kora.conformance.capture import captured
    from kora.db.bootstrap import publish
    from kora.db.connection import Database
    from kora.observability import LoggingSettings
    from kora.standalone._startup import prepare_database, prepare_directory
    from tests.api.personal_mcp import running_worker
    from tests.api.test_report_scenario import recorded_service
    from tests.cel_eval.isolated import isolated_owner
    from tests.client.support import running_app
    from tests.plugins.authentication.support import AuthorityClock
    from tests.support.output_bindings import publication_binding
    from tests.support.parameter_bindings import parameter_binding

    assert os.getpid() == os.getpgrp()
    clock = AuthorityClock()
    settings, exists = prepare_directory(directory)
    fd = os.open(directory / ".kora-data", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        issued = await prepare_database(settings, exists, clock)
        publish(issued, sys.stdout)
        sys.stdout.flush()
        with (
            captured(COMPONENT, LoggingSettings(), "recorded", clock.now) as capture,
            isolated_owner() as owner,
        ):
            database = Database(settings, observe_sqlite_serving=True)
            try:
                service = recorded_service(
                    directory,
                    database,
                    clock,
                    capture,
                    ['{"owner":"docs"}', '{"owner":"engineering"}'],
                    [],
                    asyncio.Queue(),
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
    finally:
        os.close(fd)


def inspectable(root: Path) -> None:
    identity = security().identify(os.getpid())
    assert identity is not None
    data = os.open(root / ".kora-data", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(data, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with socket.socket() as endpoint, managed_service(root):
            endpoint.bind(("127.0.0.1", 0))
            endpoint.listen()
            runtime = PersonalRuntime(
                url=f"http://127.0.0.1:{endpoint.getsockname()[1]}",
                pid=identity.pid,
                pgid=identity.pid,
                identity=identity,
            )
            sys.stdout.write(runtime.model_dump_json() + "\n")
            sys.stdout.flush()
            sys.stdin.read(1)
    finally:
        os.close(data)


def interrupt_start(number: int) -> None:
    child: asyncio.subprocess.Process | None = None

    async def starting(
        directory: Path,
        environment: Mapping[str, str],
        port: int,
        output: int,
        log: int,
    ) -> asyncio.subprocess.Process:
        nonlocal child
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            "import sys; print('started', flush=True); sys.stdin.read(1)",
            cwd=directory,
            env=environment,
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=log,
        )
        assert child.stdout is not None
        assert await child.stdout.readline() == b"started\n"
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


if __name__ == "__main__":
    with personal_security(personal_access()):
        if sys.argv[1] == "inspect":
            inspectable(Path(sys.argv[2]))
        elif sys.argv[1] == "interrupt":
            import typer

            try:
                interrupt_start(int(sys.argv[2]))
            except typer.Exit as error:
                sys.exit(error.exit_code)
        elif sys.argv[1] == "api":
            root = Path(sys.argv[2])
            with managed_service(root):
                asyncio.run(serve(root))
        else:
            personal_command(
                os.environ,
                True,
                port=0,
                codex=os.path.realpath(sys.executable),
                launch=launch,
            )
