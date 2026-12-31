from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import report
from kora.client.settings import CLI_CREDENTIAL_VARIABLE, read_client_settings
from kora.client.transport import PrunedWorktrees
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.worktrees.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora worktrees prune finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def prune_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    older_than_seconds: int,
    dry_run: bool,
    as_json: bool,
) -> None:
    async def call() -> PrunedWorktrees:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.prune_worktrees(
                older_than_seconds=older_than_seconds, dry_run=dry_run
            )

    def summary(result: PrunedWorktrees) -> str:
        action = "Would remove" if result.response.dry_run else "Removed"
        return f"{action} {result.response.worktrees} Kora worktrees."

    report(
        diagnostics, FINISHED, call, as_json, summary, lambda result: result.document
    )
