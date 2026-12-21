import json
from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import report
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import (
    CurrentSession,
    ListedRunEvents,
    SavedRunInputs,
    SavedRunResult,
)
from kora.models.run_events import SystemEventActor
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.identity import instant_wire

SESSION_FINISHED = CATALOG.register(
    EventSpec(
        "cli.session.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora session finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)
EVENTS_FINISHED = CATALOG.register(
    EventSpec(
        "cli.events.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora events finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)
INPUTS_FINISHED = CATALOG.register(
    EventSpec(
        "cli.inputs.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora inputs finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)
RESULT_FINISHED = CATALOG.register(
    EventSpec(
        "cli.result.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora result finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def session_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    cursor: str | None,
    as_json: bool,
) -> None:
    async def call() -> CurrentSession:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.get_current_session(cursor=cursor)

    def summary(result: CurrentSession) -> str:
        page = result.response
        lines = [f"Signed in as {page.owner}"]
        for item in page.items:
            access = "yes" if item.transcripts else "no"
            lines.append(f"{item.name}  transcripts={access}")
        if not page.items:
            lines.append("No accessible namespaces.")
        if page.next_cursor:
            lines.append(f"Next cursor {page.next_cursor}")
        return "\n".join(lines)

    report(
        diagnostics,
        SESSION_FINISHED,
        call,
        as_json,
        summary,
        lambda result: result.document,
    )


def inputs_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    async def call() -> SavedRunInputs:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.get_run_inputs(resolved_namespace, run_id)

    report(
        diagnostics,
        INPUTS_FINISHED,
        call,
        as_json,
        lambda result: (
            "Run inputs truncated. Preview unavailable."
            if result.response.truncated
            else json.dumps(result.response.params, indent=2)
        ),
        lambda result: result.document,
        api_hints={"API005": "Reading run inputs requires transcript access."},
    )


def result_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    async def call() -> SavedRunResult:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.get_run_result(resolved_namespace, run_id)

    report(
        diagnostics,
        RESULT_FINISHED,
        call,
        as_json,
        lambda result: json.dumps(result.response.output),
        lambda result: result.document,
        api_hints={
            "API001": (
                "Check the run status with kora runs or kora events. "
                "Saved results require a successful run and transcript access."
            )
        },
    )


def _summary(result: ListedRunEvents) -> str:
    lines: list[str] = []
    for event in result.response.items:
        actor = event.actor
        author = actor.component if isinstance(actor, SystemEventActor) else actor.owner
        kind = event.kind.encode("unicode_escape").decode("ascii")
        fields = [instant_wire(event.at), event.id, kind, author]
        if event.node_instance_id is not None:
            fields.append(event.node_instance_id)
        if event.attempt_id is not None:
            fields.append(event.attempt_id)
        if event.node_path is not None:
            fields.append(f"node={event.node_path}")
        if event.selected_targets is not None:
            fields.append("targets=" + (", ".join(event.selected_targets) or "[]"))
        if event.reason is not None:
            fields.append(f"reason={event.reason}")
        lines.append(" ".join(fields))
    if result.response.next_cursor is not None:
        lines.append(f"Next cursor {result.response.next_cursor}")
    return "\n".join(lines) if lines else "No events."


def events_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    limit: str | None,
    cursor: str | None,
    follow: bool,
    as_json: bool,
) -> None:
    async def call() -> ListedRunEvents:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.list_run_events(
                resolved_namespace,
                run_id,
                limit=limit,
                cursor=cursor,
                follow=follow,
            )

    report(
        diagnostics,
        EVENTS_FINISHED,
        call,
        as_json,
        _summary,
        lambda result: result.document,
    )
