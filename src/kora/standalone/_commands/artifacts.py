from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from kora.observability import ProcessDiagnostics
from kora.standalone._commands.options import CURSOR_HELP, PATCH_HELP


class LineageDirectionOption(StrEnum):
    UPSTREAM = "upstream"
    DOWNSTREAM = "downstream"


def register_git(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="patches",
        help=(
            "List Team Git patches. Use --attempt and --output to save a verified "
            "patch with transcript access. Review untrusted changes before use."
        ),
    )
    def patches(
        run_id: str,
        attempt: str | None = typer.Option(None, "--attempt", help="Patch attempt ID."),
        output: Annotated[
            Path | None,
            typer.Option("--output", help="New file for the complete patch."),
        ] = None,
        offset: str | None = typer.Option(
            None,
            "--offset",
            help="Read one page with --attempt and --json. Start at 0.",
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(
            False, "--json", help="Print the API response or saved patch metadata."
        ),
    ) -> None:
        from kora.cli.patches import patches_command

        patches_command(
            environment,
            diagnostics,
            run_id,
            attempt,
            output,
            offset,
            namespace,
            as_json,
        )

    worktrees = typer.Typer(help="Manage Kora worktrees on a personal service.")
    app.add_typer(worktrees, name="worktrees")

    @worktrees.command(
        name="prune",
        help="Remove Kora worktrees, branches and patches for finished runs.",
    )
    def prune_worktrees(
        older_than_seconds: int = typer.Option(
            0, "--older-than-seconds", min=0, max=2147483647
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Only count eligible worktrees."
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.worktrees import prune_command

        prune_command(environment, diagnostics, older_than_seconds, dry_run, as_json)


def register_reads(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="artifacts",
        short_help="List published artifact metadata for a run.",
        help="List published artifact metadata for a run." + PATCH_HELP,
    )
    def artifacts(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.artifacts import artifacts_command

        artifacts_command(
            environment, diagnostics, run, namespace, limit, cursor, as_json
        )

    @app.command(
        name="artifact", help="Inspect metadata and bounded preview for an artifact."
    )
    def artifact(
        artifact_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.artifacts import artifact_command

        artifact_command(environment, diagnostics, artifact_id, namespace, as_json)

    @app.command(
        name="lineage", help="Traverse upstream or downstream artifact lineage."
    )
    def lineage(
        artifact_id: str,
        direction: Annotated[
            LineageDirectionOption,
            typer.Option(
                "--direction", metavar="DIRECTION", help="upstream or downstream"
            ),
        ],
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.artifacts import lineage_command

        lineage_command(
            environment,
            diagnostics,
            artifact_id,
            "upstream"
            if direction is LineageDirectionOption.UPSTREAM
            else "downstream",
            namespace,
            limit,
            cursor,
            as_json,
        )
