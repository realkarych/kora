from collections.abc import Mapping

from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.client.documents import NAMESPACE
from kora.client.operations import response_document
from kora.client.run_filters import NAME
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


def _key_guidance(binding_id: str) -> str:
    return (
        f"Keep the existing WEBHOOK_{binding_id} signing key in "
        "KORA_API_WEBHOOK_SECRETS unless deliberately rotating it. "
        "Create it with mode 0600 only if absent."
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
    for field, name in (("graph", graph), ("trigger_name", trigger_name)):
        if not NAMESPACE.fullmatch(name):
            invalid_argument(
                f"invalid {field} (expected {NAME})",
                as_json,
                details={"field_path": field, "rule": "invalid_id", "expected": NAME},
            )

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
            invalid_argument("invalid webhook arguments", as_json)
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.webhook(command)

    def summary(result: WebhookResult) -> str:
        if not result.response.items:
            if action == "set":
                return (
                    "Webhook updated. Ask a Viewer for the binding ID. "
                    + _key_guidance("<binding_id>")
                )
            return "No webhook binding." if action == "show" else "Webhook updated."
        item = result.response.items[0]
        state = "paused" if item.paused else "active"
        text = f"{item.name} {item.binding_id} {state}"
        if action == "set":
            text += "\n" + _key_guidance(item.binding_id)
        return text

    report(diagnostics, FINISHED, call, as_json, summary, response_document)
