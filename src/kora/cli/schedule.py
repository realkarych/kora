from collections.abc import Mapping

import typer

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import EXIT_USAGE, report
from kora.cli.parameters import trigger_parameters
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ScheduleResult
from kora.models.schedules import ScheduleCommand
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.schedule.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora schedule finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def summary(result: ScheduleResult, action: str) -> str:
    if not result.response.items:
        return "No weekly schedule." if action == "show" else "Weekly schedule updated."
    item = result.response.items[0]
    next_fire = (
        "paused"
        if item.next_fire_at is None
        else f"next {item.next_fire_at.isoformat()}"
    )
    text = f"{item.graph_version} {item.day} {item.time} {item.timezone}, {next_fire}"
    if item.last is not None:
        last = item.last
        text += (
            f"\nLast {last.at.isoformat()} {last.outcome} {last.run_id or last.reason}"
        )
    return text


def schedule_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    action: str,
    graph: str,
    fields: dict[str, str | None],
    params: tuple[str, ...],
    as_json: bool,
) -> None:
    async def call() -> ScheduleResult:
        if action == "set":
            missing = [
                "--" + name.replace("_", "-")
                for name, value in fields.items()
                if value is None
            ]
            if missing:
                typer.echo(
                    f"kora: schedule set requires {', '.join(missing)}",
                    err=True,
                )
                raise typer.Exit(EXIT_USAGE)
        ns = read_namespace(environment, namespace)
        try:
            command = ScheduleCommand.model_validate(
                {
                    "namespace": ns,
                    "graph": graph,
                    "action": action,
                    **{k: v for k, v in fields.items() if v is not None},
                    **({"params": trigger_parameters(params)} if params else {}),
                }
            )
        except (ValueError, RecursionError):
            typer.echo("kora: invalid schedule arguments", err=True)
            raise typer.Exit(EXIT_USAGE) from None
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.schedule(command)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: summary(result, action),
        lambda result: result.document,
    )
