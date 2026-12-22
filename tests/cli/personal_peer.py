import asyncio
import json
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path

from kora.__main__ import personal_identity
from kora.cli.personal import personal_command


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
    import fcntl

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


if __name__ == "__main__":
    if sys.argv[1] == "api":
        asyncio.run(serve(Path(sys.argv[2])))
    else:
        personal_command(
            os.environ,
            personal_identity,
            True,
            port=0,
            codex=os.path.realpath(sys.executable),
            launch=launch,
        )
