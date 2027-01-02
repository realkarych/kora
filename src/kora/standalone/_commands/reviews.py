from collections.abc import Mapping
from typing import Annotated

import typer

from kora.observability import ProcessDiagnostics
from kora.standalone._commands.options import operator_profile

INBOX_HELP = " Requires a team installation (kora serve-team)."
BOUND_HELP = " Requires commit-bound review routes, unavailable in personal mode."


def register_inbox(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="personal-inbox",
        help="List Personal Inbox items or mark one read.",
    )
    def personal_inbox(
        operation: Annotated[
            str | None, typer.Argument(help="Use ack to mark an item read.")
        ] = None,
        item: Annotated[
            str | None, typer.Argument(help="Personal Inbox item ID.")
        ] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        status: str = typer.Option("all", "--status"),
        limit: int = typer.Option(50, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import personal_inbox_command

        personal_inbox_command(
            environment,
            diagnostics,
            namespace,
            operation,
            item,
            status,
            limit,
            cursor,
            as_json,
        )

    @app.command(
        name="inbox",
        help="List pending questions or inspect a result." + INBOX_HELP,
    )
    def inbox(
        item: Annotated[str | None, typer.Argument(help="Question ID.")] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        cursor: str | None = typer.Option(
            None,
            "--cursor",
            help="Keep the same filters as the first page. The page size is fixed.",
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import inbox_command

        inbox_command(environment, diagnostics, namespace, item, cursor, as_json)

    @app.command(
        name="respond", help="Approve or reject an exact Inbox revision." + INBOX_HELP
    )
    def respond(
        item: str,
        revision: str = typer.Option(..., "--revision"),
        decision: str = typer.Option(..., "--decision", help="approve or reject"),
        comments: str = typer.Option("", "--comments"),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import inbox_command

        inbox_command(
            environment,
            diagnostics,
            namespace,
            item,
            None,
            as_json,
            (revision, decision, comments),
        )

    @app.command(
        name="bound-inbox",
        help="List or inspect commit-bound approvals." + BOUND_HELP,
    )
    def bound_inbox(
        item: Annotated[str | None, typer.Argument(help="Approval ID.")] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        cursor: str | None = typer.Option(
            None,
            "--cursor",
            help="Keep the same filters as the first page. The page size is fixed.",
        ),
        status: str | None = typer.Option(None, "--status"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import bound_inbox_command

        bound_inbox_command(
            environment, diagnostics, namespace, item, cursor, status, as_json
        )

    @app.command(
        name="bound-respond",
        help="Decide a commit-bound approval revision." + BOUND_HELP,
    )
    def bound_respond(
        item: str,
        revision: str = typer.Option(..., "--revision"),
        decision: str = typer.Option(..., "--decision", help="approve or reject"),
        comments: str = typer.Option("", "--comments"),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import bound_inbox_command

        bound_inbox_command(
            environment,
            diagnostics,
            namespace,
            item,
            None,
            None,
            as_json,
            (revision, decision, comments),
        )


def register_evaluations(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    evaluations = typer.Typer(help="Check saved graph outputs against expected JSON.")
    app.add_typer(evaluations, name="eval")

    @evaluations.command(
        name="reports",
        help="List recorded staging evaluations or inspect a saved plan.",
    )
    def evaluation_reports(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        plan: str | None = typer.Option(None, "--plan"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.evaluations import reports_command

        reports_command(environment, diagnostics, graph, namespace, plan, as_json)

    @evaluations.command(
        name="action",
        help="Read a recorded staging command from stdin as JSON (up to 32 KiB).",
    )
    def evaluation_action(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.evaluations import action_command

        action_command(environment, diagnostics, graph, namespace, as_json)

    @evaluations.command(
        name="review",
        help=(
            "Read evidence or use --action with a JSON command on stdin. "
            "Assess a run, remark, propose a change or create a local graph_draft. "
            "Save judge_settings once per version. Assess can send the selected "
            "step data and incur charges. Set judge=false to skip the judge. "
            "Use judge_preflight before judge and judge_calibrate. "
            "Recorded comparisons allow up to 64 attempts and 400 events per run. "
            "Preview with matrix_preview. Live matrix_run sends reviewed "
            "inputs to a configured provider and requires spend authorization."
        ),
    )
    def review_run(
        run_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        action: bool = typer.Option(False, "--action"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.run_review import review_command

        review_command(
            operator_profile(environment, None),
            diagnostics,
            run_id,
            namespace,
            action,
            as_json,
        )

    @evaluations.command(
        name="compare",
        help=(
            "Compare two pinned versions using saved runs. Read the comparison "
            "request from standard input as JSON (up to 64 KiB and eight cases)."
        ),
    )
    def compare_evals(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.eval_compare import compare_command

        compare_command(environment, diagnostics, graph, namespace, as_json)


def register_experiments(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    experiments = typer.Typer(
        help="Run a recorded support-topic experiment. "
        "Requires a recorded team installation. "
        "Set KORA_URL and KORA_TOKEN using team credentials."
    )
    app.add_typer(experiments, name="experiment")

    @experiments.command(
        name="show", help="Inspect staging intake or your blind queue."
    )
    def experiment_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        labels: bool = typer.Option(False, "--labels"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.experiments import experiment_command

        experiment_command(
            environment, diagnostics, graph, namespace, as_json, labels=labels
        )

    @experiments.command(
        name="action", help="Read a staging action from JSON on stdin."
    )
    def experiment_action(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.experiments import experiment_command

        experiment_command(
            environment, diagnostics, graph, namespace, as_json, labels=None
        )
