from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ListedActions
from kora.models.action_status import (
    DryRunAction,
    ExternalActionPage,
    PublicationAction,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.identity import instant_wire

ACTIONS_FINISHED = CATALOG.register(
    EventSpec(
        "cli.actions.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora actions finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


_MENTION_FALLBACKS = {
    "pending": "GitHub mention comment queued.",
    "requested": "GitHub mention comment requested.",
    "delivered": "GitHub confirmed the mention comment. Recipient delivery is unknown.",
    "failed": "GitHub did not confirm the mention comment.",
}


def _format_mention_comment(item: PublicationAction) -> str | None:
    status = item.notification_status
    if status is None or status == "none":
        return None
    detail = item.notification_detail.strip() if item.notification_detail else ""
    return f"  {detail or _MENTION_FALLBACKS[status]}"


def format_actions(page: ExternalActionPage) -> str:
    lines: list[str] = []
    for item in page.items:
        if isinstance(item, DryRunAction):
            lines.append(
                f"Dry run {item.step} {item.destination} {item.status} "
                f"{item.intent_digest}"
            )
            continue
        if isinstance(item, PublicationAction):
            lines.append(
                f"{instant_wire(item.observed_at)} {item.step} "
                f"{item.destination} {item.status}"
            )
            lines.append(f"  Artifact {item.artifact_digest}")
            if item.publication_status:
                lines.append(f"  Publication {item.publication_status}")
            if item.reason:
                lines.append(f"  Reason {item.reason}")
            mention = _format_mention_comment(item)
            if mention is not None:
                lines.append(mention)
            if item.approval_id is not None:
                lines.append(f"  Approval {item.approval_id}")
            if item.number is not None:
                lines.append(
                    f"  {item.action_kind} #{item.number} {item.url or ''}".rstrip()
                )
            continue
        lines.append(
            f"{instant_wire(item.observed_at)} {item.step} {item.approval_id} "
            f"{item.action_kind} {item.status}"
        )
        lines.append(
            f"  Bound {item.bound_commit_sha}  "
            f"Head {item.observed_head_sha or 'unknown'}"
        )
        if item.reason:
            lines.append(f"  Reason {item.reason}")
        if item.number is not None:
            lines.append(f"  PR #{item.number} {item.url or ''}".rstrip())
    if page.next_cursor is not None:
        lines.append(f"Next cursor {page.next_cursor}")
    return "\n".join(lines) if lines else "No external actions."


def actions_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    limit: str | None,
    cursor: str | None,
    as_json: bool,
    lookup: str | None = None,
) -> None:
    """Run `kora actions` against the configured HTTP API."""

    check_path_id("run_id", run_id, as_json)
    check_namespace(namespace, as_json)

    async def call() -> ListedActions:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.list_run_actions(
                resolved_namespace,
                run_id,
                limit=limit,
                cursor=cursor,
                lookup=lookup,
            )

    report(
        diagnostics,
        ACTIONS_FINISHED,
        call,
        as_json,
        lambda result: format_actions(result.response),
        lambda result: result.document,
    )
