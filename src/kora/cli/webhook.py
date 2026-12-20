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
from kora.client.transport import WebhookResult
from kora.models.webhooks import WebhookCommand
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.webhook.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora webhook finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def webhook_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    action: str,
    graph: str,
    trigger_name: str,
    as_json: bool,
) -> None:
    async def call() -> WebhookResult:
        ns = read_namespace(environment, namespace)
        try:
            command = WebhookCommand.model_validate(
                {
                    "namespace": ns,
                    "graph": graph,
                    "trigger_name": trigger_name,
                    "action": action,
                }
            )
        except ValidationError:
            typer.echo("kora: invalid webhook arguments", err=True)
            raise typer.Exit(EXIT_USAGE) from None
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.webhook(command)

    def summary(result: WebhookResult) -> str:
        if not result.response.items:
            return "No webhook binding." if action == "show" else "Webhook updated."
        item = result.response.items[0]
        state = "paused" if item.paused else "active"
        return f"{item.name} {item.binding_id} {state}"

    report(
        diagnostics, FINISHED, call, as_json, summary, lambda result: result.document
    )
