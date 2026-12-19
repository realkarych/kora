import json
from collections.abc import Mapping

import typer
from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import EXIT_USAGE, report
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import InboxResult
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.inbox import InboxAnswer

FINISHED = CATALOG.register(
    EventSpec(
        "cli.inbox.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "Inbox request finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def inbox_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    item: str | None,
    cursor: str | None,
    as_json: bool,
    reply: tuple[str, str, str] | None = None,
) -> None:
    if item is not None and cursor is not None:
        typer.echo("kora: a cursor applies only to the list", err=True)
        raise typer.Exit(EXIT_USAGE)
    answer = None
    if reply is not None:
        try:
            answer = InboxAnswer.model_validate(
                dict(zip(("revision", "decision", "comments"), reply, strict=True))
            )
        except ValidationError:
            typer.echo(
                "kora: check revision, decision and comments (2048 characters max)",
                err=True,
            )
            raise typer.Exit(EXIT_USAGE) from None

    async def call() -> InboxResult:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.inbox(ns, item, cursor=cursor, answer=answer)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: json.dumps(result.document, indent=2),
        lambda result: result.document,
    )
