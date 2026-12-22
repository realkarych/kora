import sys
from pathlib import Path

import typer

from kora.__main__ import EXIT_CONFIGURATION, main, serve_sqlite_api
from kora.api.exchange import COMPONENT
from kora.api.serving import ServingRefusal, refuse
from kora.observability import current_diagnostics
from kora.protocols.time import SystemClock
from kora.standalone._startup import StartupRefused, own_personal_state

application = typer.Typer()
opened_database_files: set[str] = set()


def observe_open(name: str, arguments: tuple[object, ...]) -> None:
    if name == "open" and isinstance(arguments[0], str):
        basename = Path(arguments[0]).name
        if basename in {"kora.db", "kora.db-wal", "kora.db-shm", "kora.db-journal"}:
            opened_database_files.add(basename)


@application.callback(invoke_without_command=True)
def launch() -> None:
    diagnostics = current_diagnostics()
    assert diagnostics is not None
    log = diagnostics.logger(COMPONENT)
    try:
        with own_personal_state(
            Path.cwd(), SystemClock(), diagnostics, sys.stdout
        ) as settings:
            result = serve_sqlite_api(
                settings,
                harness="claude",
                worker_uncertainty="2000",
                scheduler_enabled=True,
                port=int(sys.argv[1]),
                diagnostics=diagnostics,
                log=log,
                tls_context=None,
                console_origin=None,
            )
    except StartupRefused:
        assert not opened_database_files
        raise typer.Exit(
            refuse(log, ServingRefusal.SQLITE_UNPREPARED, EXIT_CONFIGURATION)
        ) from None
    raise typer.Exit(result)


if __name__ == "__main__":
    sys.addaudithook(observe_open)
    sys.exit(main(argv=[], application=application))
