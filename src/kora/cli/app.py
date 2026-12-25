import fcntl
import io
import os
import stat
from typing import TYPE_CHECKING, TextIO

import typer
from typer.core import TyperCommand, TyperOption

from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics

if TYPE_CHECKING:
    from typer._click import Context

PROGRAM_NAME: str = "kora"
STDERR_DESCRIPTOR: int = 2
UNINSTALLED_VERSION: str = "uninstalled"
CLI_COMPONENT: str = CATALOG.register_component("cli")

PROCESS_STARTED: EventSpec = CATALOG.register(
    EventSpec(
        name="process.started",
        component=CLI_COMPONENT,
        level=Level.DEBUG,
        message="process started",
        fields={},
    )
)
PROCESS_STOPPED: EventSpec = CATALOG.register(
    EventSpec(
        name="process.stopped",
        component=CLI_COMPONENT,
        level=Level.DEBUG,
        message="process stopped",
        fields={"exit_code": FieldKind.INTEGER},
    )
)
PROCESS_FAILED: EventSpec = CATALOG.register(
    EventSpec(
        name="process.failed",
        component=CLI_COMPONENT,
        level=Level.CRITICAL,
        message="the process stopped on an unhandled error",
        fields={"exception": FieldKind.EXCEPTION, "exit_code": FieldKind.INTEGER},
    )
)
THREAD_FAILED: EventSpec = CATALOG.register(
    EventSpec(
        name="thread.failed",
        component=CLI_COMPONENT,
        level=Level.ERROR,
        message="a thread ended on an unhandled error",
        fields={"exception": FieldKind.EXCEPTION},
    )
)


def write_stderr(text: str) -> None:
    data = text.encode("utf-8", errors="replace")
    view = memoryview(data)
    try:
        while view:
            written = os.write(STDERR_DESCRIPTOR, view)
            view = view[written:]
    except OSError:
        return


def credential_output_available(output: TextIO | None) -> bool:
    if output is None or output.closed or not output.writable():
        return False
    try:
        descriptor = output.fileno()
        mode = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
        destination = os.fstat(descriptor)
        if (
            stat.S_ISCHR(destination.st_mode)
            and destination.st_rdev == os.stat(os.devnull).st_rdev
        ):
            return False
    except io.UnsupportedOperation:
        return True
    except OSError:
        return False
    return mode in (os.O_WRONLY, os.O_RDWR)


def kora_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(PROGRAM_NAME)
    except PackageNotFoundError:
        return UNINSTALLED_VERSION


def show_version(value: bool) -> None:
    if value:
        typer.echo(f"{PROGRAM_NAME} {kora_version()}")
        raise typer.Exit()


class SingleValueCommand(TyperCommand):
    def parse_args(self, ctx: "Context", args: list[str]) -> list[str]:
        options, _, order = self.make_parser(ctx).parse_args(args.copy())
        seen: set[str] = set()
        for option in order:
            if (
                not isinstance(option, TyperOption)
                or option.multiple
                or option.is_eager
            ):
                continue
            flag = option.opts[0]
            if flag in seen:
                from kora.cli.output import invalid_argument

                invalid_argument(
                    f"Duplicate {flag}. Supply it only once.",
                    options.get("as_json") is True,
                    details={
                        "field_path": flag.removeprefix("--").replace("-", "_"),
                        "rule": "unsupported_option",
                        "expected": "supply only once",
                    },
                )
            seen.add(flag)
        return super().parse_args(ctx, args)


def build_app() -> typer.Typer:
    app = typer.Typer(
        name=PROGRAM_NAME,
        help=(
            "Start with kora up and kora run graph.py. For manual setup, set "
            "KORA_PERSONAL_CODEX or KORA_PERSONAL_PI to the real executable "
            "and run kora api from a private working directory. See kora api --help."
        ),
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )

    @app.callback(invoke_without_command=True)
    def root(
        show: bool = typer.Option(
            False,
            "--version",
            callback=show_version,
            is_eager=True,
            help="Print the kora version and exit.",
        ),
    ) -> None:
        return None

    @app.command(
        name="trace",
        cls=SingleValueCommand,
        help=(
            "Inspect an attempt with transcript access. Defaults to the latest "
            "failed attempt, or the latest attempt on a successful run."
        ),
    )
    def trace(
        run_id: str,
        attempt: str | None = typer.Option(
            None, "--attempt", help="Attempt ID from events."
        ),
        view: str = typer.Option(
            "outline",
            "--view",
            help="outline, prompt, validation, raw_output or turns.",
        ),
        cursor: str | None = typer.Option(None, "--cursor"),
        limit: str | None = typer.Option(
            None, "--limit", help="Turns per page (1-50)."
        ),
        max_bytes: str | None = typer.Option(
            None, "--max-bytes", help="1024-262144 bytes."
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: str | None = typer.Option(None, "--state-dir"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.trace import trace_command

        diagnostics = current_diagnostics()
        if diagnostics is None:
            raise RuntimeError("CLI diagnostics are unavailable.")
        environment = (
            os.environ
            if state_dir is None
            else {**os.environ, "KORA_STATE_DIR": state_dir}
        )
        trace_command(
            environment,
            diagnostics,
            run_id,
            attempt,
            view,
            cursor,
            limit,
            max_bytes,
            namespace,
            as_json,
        )

    return app
