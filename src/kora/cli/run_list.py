from collections.abc import Mapping

from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, reject_filter
from kora.cli.graphs import report
from kora.client.run_filters import invalid_filter
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ListedRuns
from kora.models.run_list import RunListQuery
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.identity import instant_wire

FINISHED = CATALOG.register(
    EventSpec(
        "cli.runs.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora runs finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _summary(result: ListedRuns) -> str:
    lines: list[str] = []
    for item in result.response.items:
        actor = item.initiator
        initiator = "unknown" if actor is None else f"{actor.kind} {actor.owner}"
        fields = [
            instant_wire(item.created_at),
            item.run_id,
            item.graph,
            item.graph_version_id,
            item.status,
        ]
        if item.target_key is not None:
            fields.append(f"target {item.target_key}")
        fields.append(f"initiator {initiator}")
        if item.graph_account_id is not None:
            fields.append(
                f"account {item.graph_account_id} "
                f"revision {item.graph_account_revision}"
            )
        lines.append("  ".join(fields))
    if result.response.next_cursor is not None:
        lines.append(f"Next cursor {result.response.next_cursor}")
    return "\n".join(lines) or "No matching runs."


def runs_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    graph: str | None,
    target: str | None,
    status: str | None,
    since: str | None,
    until: str | None,
    limit: str | None,
    cursor: str | None,
    as_json: bool,
) -> None:
    check_namespace(namespace, as_json)
    values = {
        key: value
        for key, value in (
            ("graph", graph),
            ("target", target),
            ("status", status),
            ("since", since),
            ("until", until),
            ("limit", limit),
            ("cursor", cursor),
        )
        if value is not None
    }
    try:
        query = RunListQuery.from_parameters(values)
    except ValidationError as error:
        reject_filter(invalid_filter(error, values) or "limit", as_json)
    except ValueError:
        reject_filter("limit", as_json)

    async def call() -> ListedRuns:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.list_runs(
                ns,
                graph=graph,
                target=target,
                status=query.status,
                since=since,
                until=until,
                limit=limit,
                cursor=cursor,
            )

    report(
        diagnostics, FINISHED, call, as_json, _summary, lambda result: result.document
    )
