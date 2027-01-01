from collections.abc import Mapping

import typer

from kora.observability import ProcessDiagnostics
from kora.standalone._commands.options import (
    CURSOR_HELP,
    PATCH_HELP,
    StateDir,
    Wait,
    WaitTimeout,
    operator_profile,
    state_profile,
)


def register_attempts(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(name="cancel", help="Cancel a run or preview the affected work.")
    def cancel(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        preview: bool = typer.Option(
            False, "--preview", help="Inspect without cancelling."
        ),
        cursor: str | None = typer.Option(None, "--cursor", help="Continue a preview."),
        revision: str | None = typer.Option(
            None, "--revision", help="Require this preview revision."
        ),
        reason: str | None = typer.Option(
            None,
            "--reason",
            help="Kept private and omitted from public events. Avoid secrets.",
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.run_cancellation import cancel_command

        cancel_command(
            environment,
            diagnostics,
            run,
            namespace,
            preview,
            cursor,
            revision,
            reason,
            as_json,
        )

    @app.command(
        name="cost",
        help=(
            "Inspect saved costs by attempt and model. Check even failed and cancelled "
            "runs. Early totals may be unsettled."
        ),
    )
    def cost(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.cost import cost_command

        cost_command(environment, diagnostics, run, namespace, as_json)

    @app.command(
        name="inputs",
        help=(
            "Preview saved run inputs. Limits are 16 KiB and 32 levels. "
            "Keep a local copy of large inputs for later comparison."
        ),
    )
    def inputs(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.events import inputs_command

        inputs_command(environment, diagnostics, run, namespace, as_json)

    @app.command(
        name="trace",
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
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.trace import trace_command

        trace_command(
            state_profile(environment, state_dir),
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


def register_history(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="result",
        help=(
            "Read a successful run's saved JSON output. For a failed run, "
            "inspect kora events, kora artifacts and kora inputs." + PATCH_HELP
        ),
    )
    def result(
        run: str,
        state_dir: StateDir = None,
        wait: Wait = False,
        timeout: WaitTimeout = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(
            False, "--json", help="Include run identity and usage."
        ),
    ) -> None:
        from kora.cli.events import result_command

        result_command(
            operator_profile(environment, state_dir),
            diagnostics,
            run,
            namespace,
            as_json,
            wait=wait,
            timeout=timeout,
        )

    @app.command(
        name="session", help="Show the current user and accessible namespaces."
    )
    def session(
        cursor: str | None = typer.Option(
            None,
            "--cursor",
            help="Keep the same filters as the first page. The page size is fixed.",
        ),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.events import session_command

        session_command(environment, diagnostics, cursor, as_json)

    run_commands = typer.Typer(invoke_without_command=True, no_args_is_help=False)
    app.add_typer(
        run_commands,
        name="runs",
        help="List namespace runs, newest first. Supply each filter only once.",
    )

    @run_commands.command(
        name="resolve",
        help="Resolve an interrupted attempt. Retry can repeat external effects.",
    )
    def resolve(
        run: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        retry: bool = typer.Option(False, "--retry"),
        fail: bool = typer.Option(False, "--fail"),
        revision: str | None = typer.Option(None, "--revision"),
        attempt: str | None = typer.Option(None, "--attempt"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.run_cancellation import resolve_command

        resolve_command(
            operator_profile(environment, state_dir),
            diagnostics,
            run,
            namespace,
            retry,
            fail,
            revision,
            attempt,
            as_json,
        )

    @run_commands.command(
        name="signal", help="Resume a waiting node with JSON from stdin."
    )
    def signal_run(
        run: str,
        node: str,
        event: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal_extensions import signal_command

        signal_command(
            operator_profile(environment, state_dir),
            diagnostics,
            run,
            node,
            event,
            namespace,
            as_json,
        )

    @run_commands.callback()
    def runs(
        ctx: typer.Context,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        graph: str | None = typer.Option(None, "--graph"),
        target: str | None = typer.Option(None, "--target"),
        status: str | None = typer.Option(None, "--status"),
        since: str | None = typer.Option(
            None, "--since", help="Created at or after this UTC timestamp."
        ),
        until: str | None = typer.Option(
            None, "--until", help="Created before this UTC timestamp."
        ),
        limit: str | None = typer.Option(
            None, "--limit", help="Page size from 1 to 100 (default 50)."
        ),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.run_list import runs_command

        if ctx.invoked_subcommand is not None:
            if as_json or any(
                value is not None
                for value in (
                    state_dir,
                    namespace,
                    graph,
                    target,
                    status,
                    since,
                    until,
                    limit,
                    cursor,
                )
            ):
                from kora.cli.output import invalid_argument

                invalid_argument("Pass options after the runs subcommand.", as_json)
            return

        runs_command(
            operator_profile(environment, state_dir),
            diagnostics,
            namespace,
            graph,
            target,
            status,
            since,
            until,
            limit,
            cursor,
            as_json,
        )


def register_activity(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(name="events", help="Read a finite page of saved run events.")
    def events(
        run: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        follow: bool = typer.Option(
            False, "--follow", help="Unavailable in this profile."
        ),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.events import events_command

        events_command(
            state_profile(environment, state_dir),
            diagnostics,
            run,
            namespace,
            limit,
            cursor,
            follow,
            as_json,
        )

    @app.command(name="actions", help="List external action status for a run.")
    def actions(
        run: str,
        state_dir: StateDir = None,
        lookup: str | None = typer.Option(
            None, "--lookup", help="Read a saved publication by intent digest."
        ),
        receipt: bool = typer.Option(
            False, "--receipt", help="Show the complete JSON receipt page."
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.action_status import actions_command

        actions_command(
            operator_profile(environment, state_dir),
            diagnostics,
            run,
            namespace,
            limit,
            cursor,
            as_json or receipt,
            lookup,
        )
