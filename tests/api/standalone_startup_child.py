import sys
from pathlib import Path

import typer

from kora.__main__ import EXIT_CONFIGURATION, main, serve_sqlite_api
from kora.api.exchange import COMPONENT
from kora.api.serving import ServingRefusal, refuse
from kora.observability import current_diagnostics
from kora.protocols.time import SystemClock
from kora.standalone._startup import StartupRefused, prepare_local_state

application = typer.Typer()


@application.callback(invoke_without_command=True)
def launch() -> None:
    diagnostics = current_diagnostics()
    assert diagnostics is not None
    log = diagnostics.logger(COMPONENT)
    try:
        settings = prepare_local_state(
            Path.cwd(), SystemClock(), diagnostics, sys.stdout
        )
    except StartupRefused:
        raise typer.Exit(
            refuse(log, ServingRefusal.SQLITE_UNPREPARED, EXIT_CONFIGURATION)
        ) from None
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
    raise typer.Exit(result)


if __name__ == "__main__":
    sys.exit(main(argv=[], application=application))
