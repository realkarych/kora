from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

import typer

from kora.observability import ProcessDiagnostics
from kora.standalone._commands.options import (
    CURSOR_HELP,
    PATCH_HELP,
    WEBHOOK_HTTPS_HELP,
    StateDir,
    Wait,
    WaitTimeout,
    operator_profile,
    state_profile,
)

GRAPH_VERSION_HELP = "Graph version ID (gv_... from deploy or launchable-graphs)."
START_KEY_HELP = (
    "Optional. Omit for a new run. For retries, reuse the same key and inputs "
    "with the same graph version."
)


def register_deployment(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(name="compile", help="Compile a local Python graph to JSON IR.")
    def compile_source(
        path: Annotated[str, typer.Argument(help="Local Python graph source.")],
        output_format: str | None = typer.Option(
            None, "--format", help="Required output format: json."
        ),
    ) -> None:
        from kora.cli.compile import compile_command

        compile_command(diagnostics, path, output_format)

    @app.command(
        name="preflight",
        short_help="Check a graph before deployment.",
        help="Check a Python, JSON or YAML graph against this installation "
        "without publishing it or starting a run. Exit 1 if unsupported.",
    )
    def preflight(
        path: Path,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import preflight_command

        preflight_command(
            operator_profile(environment, state_dir), diagnostics, path, as_json
        )

    @app.command(
        name="deploy",
        short_help="Deploy a Python, JSON or YAML graph.",
        help="Deploy a Python, JSON or YAML graph without external command files. "
        "Python graphs are compiled statically.",
    )
    def deploy(
        path: Path,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import deploy_command

        deploy_command(
            operator_profile(environment, state_dir), diagnostics, path, as_json
        )

    @app.command(
        name="stage-candidate", help="Stage a trial prompt on a protected team graph."
    )
    def stage_candidate(
        path: Path,
        expected_revision: Annotated[
            int,
            typer.Option(
                "--expected-revision",
                min=1,
                max=2147483647,
                help="Protection revision from candidates.",
            ),
        ],
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import stage_candidate_command

        stage_candidate_command(
            environment, diagnostics, path, expected_revision, as_json
        )

    @app.command(
        name="candidates",
        help="Inspect a team graph's protection and trial candidates.",
    )
    def candidates(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import candidates_command

        candidates_command(environment, diagnostics, namespace, graph, as_json)

    @app.command(
        name="set-default",
        help="Select the default graph version for future starts.",
    )
    def set_default(
        graph: str,
        graph_version: Annotated[
            str,
            typer.Option(
                "--graph-version", help=GRAPH_VERSION_HELP + " Select this version."
            ),
        ],
        expected_graph_version: Annotated[
            str,
            typer.Option(
                "--expected-graph-version",
                help=GRAPH_VERSION_HELP + " Current default version.",
            ),
        ],
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import set_default_command

        set_default_command(
            state_profile(environment, state_dir),
            diagnostics,
            namespace,
            graph,
            graph_version,
            expected_graph_version,
            as_json,
        )


def register_inspection(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="launchable-graphs",
        help="List active graphs or inspect inputs and topology.",
    )
    def launchable_graphs(
        graph: Annotated[str | None, typer.Argument(help="Graph to inspect.")] = None,
        state_dir: StateDir = None,
        graph_version: str | None = typer.Option(
            None,
            "--graph-version",
            help=GRAPH_VERSION_HELP + " Inspect without changing the default.",
        ),
        topology: bool = typer.Option(
            False, "--topology", help="Show nodes and edges for --graph-version."
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(
            None, "--limit", help="Registry names per page (1-100)."
        ),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.launchable_graphs import launchable_command

        launchable_command(
            state_profile(environment, state_dir),
            diagnostics,
            graph,
            graph_version,
            namespace,
            limit,
            cursor,
            as_json,
            topology,
        )

    rotation_app = typer.Typer(no_args_is_help=True)
    app.add_typer(
        rotation_app, name="rotation", help="Inspect Personal graph rotation."
    )

    @rotation_app.command(name="show")
    def rotation_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.graphs import graph_state_command

        graph_state_command(
            state_profile(environment, state_dir),
            diagnostics,
            namespace,
            graph,
            as_json,
            rotation=True,
        )

    state_app = typer.Typer(no_args_is_help=True)
    app.add_typer(state_app, name="state", help="Inspect Personal graph state.")

    @state_app.command(name="show")
    def state_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.graphs import graph_state_command

        graph_state_command(
            state_profile(environment, state_dir),
            diagnostics,
            namespace,
            graph,
            as_json,
            rotation=False,
        )


def register_starts(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="run",
        short_help="Deploy a graph, start it and wait for the saved result.",
        help="Statically compile Python or read JSON or YAML, deploy the graph, "
        "start that exact version and wait for the saved result. A new deployment "
        "changes the graph default. Use kora up for a local service." + PATCH_HELP,
    )
    def run_graph(
        path: Path,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        idempotency_key: str | None = typer.Option(
            None, "--idempotency-key", help=START_KEY_HELP
        ),
        param: Annotated[
            list[str] | None,
            typer.Option("--param", metavar="KEY=JSON", help="Repeat for each input."),
        ] = None,
        timeout: WaitTimeout = None,
        rotation_target: str | None = typer.Option(None, "--rotation-target"),
        allow_unenforced_secrets: bool = typer.Option(
            False, "--allow-unenforced-secrets"
        ),
        as_json: bool = typer.Option(
            False, "--json", help="Include run identity and usage."
        ),
    ) -> None:
        from kora.cli.graphs import TriggerOptions, trigger_command

        trigger_command(
            state_profile(environment, state_dir),
            diagnostics,
            TriggerOptions(
                path,
                namespace,
                None,
                idempotency_key,
                allow_unenforced_secrets,
                tuple(param or ()),
                rotation_target_id=rotation_target,
                wait=True,
                timeout=timeout,
            ),
            as_json,
        )

    @app.command(
        name="trigger",
        help=(
            "Start a deployed graph with validated parameters. Replaying an accepted "
            "start with the same --idempotency-key and arguments returns the original "
            "pending receipt. Use kora runs or kora events for the current state. "
            "API003 validation failures do not consume the idempotency key."
        ),
    )
    def trigger(
        graph: str,
        state_dir: StateDir = None,
        wait: Wait = False,
        timeout: WaitTimeout = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        graph_version: str | None = typer.Option(
            None, "--graph-version", help=GRAPH_VERSION_HELP
        ),
        idempotency_key: str | None = typer.Option(
            None, "--idempotency-key", help=START_KEY_HELP
        ),
        param: Annotated[
            list[str] | None,
            typer.Option(
                "--param", help="A literal KEY=JSON value; repeat for each key."
            ),
        ] = None,
        rotation_target: str | None = typer.Option(None, "--rotation-target"),
        allow_unenforced_secrets: bool = typer.Option(
            False, "--allow-unenforced-secrets"
        ),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import TriggerOptions, trigger_command

        trigger_command(
            state_profile(environment, state_dir),
            diagnostics,
            TriggerOptions(
                graph,
                namespace,
                graph_version,
                idempotency_key,
                allow_unenforced_secrets,
                tuple(param or ()),
                rotation_target_id=rotation_target,
                wait=wait,
                timeout=timeout,
            ),
            as_json,
        )


def register_automation(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="schedule",
        help=(
            "Set, show, pause or resume a cron schedule. "
            "kora schedule set requires --graph-version, --cron and --timezone. "
            "Updating a paused schedule with set keeps it paused until resume."
        ),
    )
    def schedule(
        action: str,
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        graph_version: str | None = typer.Option(
            None, "--graph-version", help=GRAPH_VERSION_HELP
        ),
        cron: str | None = typer.Option(
            None, "--cron", help="Five cron fields or a macro such as @daily."
        ),
        misfire: str | None = typer.Option(
            None, "--misfire", help="skip (default) or fire_once after downtime."
        ),
        misfire_grace: str | None = typer.Option(
            None,
            "--misfire-grace",
            help="Grace for skip in seconds (60–86400, default 300).",
        ),
        timezone: str | None = typer.Option(None, "--timezone", help="IANA time zone"),
        param: Annotated[
            list[str] | None,
            typer.Option("--param", metavar="KEY=JSON", help="Repeat for each input."),
        ] = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.schedule import schedule_command

        schedule_command(
            environment,
            diagnostics,
            namespace,
            action,
            graph,
            {
                "graph_version": graph_version,
                "cron": cron,
                "timezone": timezone,
                "misfire": misfire,
                "misfire_grace_seconds": misfire_grace,
            },
            tuple(param or ()),
            as_json,
        )

    @app.command(
        name="webhook",
        help=(
            "Set, show, pause or resume a webhook binding. "
            + WEBHOOK_HTTPS_HELP
            + " For graph and trigger_name use 1-64 lowercase ASCII letters, digits "
            "or underscores, starting with a letter. After set, keep the existing "
            "WEBHOOK_<binding_id> signing key in KORA_API_WEBHOOK_SECRETS. "
            "Create it with mode 0600 only if absent."
        ),
    )
    def webhook(
        action: str,
        graph: str,
        trigger_name: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.webhook import webhook_command

        webhook_command(
            environment, diagnostics, namespace, action, graph, trigger_name, as_json
        )
