import json
import shlex
from collections.abc import Mapping

import typer
from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, invalid_version, reject_filter
from kora.cli.graphs import EXIT_USAGE, report
from kora.cli.wait import state_option
from kora.client.documents import NAMESPACE
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import GraphDetails, GraphListing, GraphMap
from kora.models.launchable_graphs import GraphVersionQuery
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.launchable_graphs.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora launchable-graphs finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def launchable_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    graph: str | None,
    graph_version: str | None,
    namespace: str | None,
    limit: str | None,
    cursor: str | None,
    as_json: bool,
    topology: bool,
) -> None:
    if topology and (graph is None or graph_version is None):
        typer.echo("kora: --topology requires a graph and --graph-version", err=True)
        raise typer.Exit(EXIT_USAGE)
    if graph is None and graph_version is not None:
        typer.echo("kora: --graph-version requires a graph", err=True)
        raise typer.Exit(EXIT_USAGE)
    if graph is not None and (limit is not None or cursor is not None):
        typer.echo("kora: page selectors apply only to the graph list", err=True)
        raise typer.Exit(EXIT_USAGE)

    check_namespace(namespace, as_json)
    if graph is not None and not NAMESPACE.fullmatch(graph):
        reject_filter("graph", as_json)
    if graph_version is not None:
        try:
            GraphVersionQuery(graph_version=graph_version)
        except ValidationError:
            invalid_version(as_json)

    state = ""

    async def call() -> GraphListing | GraphDetails | GraphMap:
        nonlocal state
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        state = state_option(settings.state_dir)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            if topology and graph is not None and graph_version is not None:
                return await client.get_graph_topology(
                    ns, graph, graph_version=graph_version
                )
            if graph is not None:
                return await client.get_launchable_graph(
                    ns, graph, graph_version=graph_version
                )
            return await client.list_launchable_graphs(ns, limit=limit, cursor=cursor)

    def summary(result: GraphListing | GraphDetails | GraphMap) -> str:
        ns = read_namespace(environment, namespace)
        if isinstance(result, GraphMap):
            view = result.response
            lines = [f"{view.graph} v{view.number} {view.graph_version_id}"]
            for label, body in (("Root", view.root), *view.subgraphs.items()):
                lines.append(label)
                for node in body.nodes:
                    call = f" ({node.body})" if node.body else ""
                    lines.append(f"  {node.id}  {node.kind}{call}")
                for edge in body.edges:
                    lines.append(
                        f"  {edge.source} -> {edge.target}  {', '.join(edge.kinds)}"
                        + (f" ({edge.input})" if edge.input else "")
                    )
            return "\n".join(lines)
        if isinstance(result, GraphDetails):
            details = result.response
            required = details.params_schema.get("required")
            params = ""
            if isinstance(required, list):
                params = "".join(
                    f" --param {shlex.quote(f'{key}=<JSON>')}"
                    for key in required
                    if isinstance(key, str) and key.isprintable() and "=" not in key
                )
            guidance = "Add --param KEY=JSON for each input."
            if params:
                guidance = (
                    "Replace <JSON> inside the quotes with a JSON value "
                    "for each required input."
                )
            return (
                f"{details.graph} v{details.number} {details.graph_version_id}\n"
                f"Input schema\n{json.dumps(details.params_schema, indent=2)}\n"
                f"kora trigger {details.graph} --namespace {ns}{state} "
                f"--graph-version {details.graph_version_id}{params}\n"
                f"{guidance}\n"
                r"In single-quoted JSON, write apostrophes as \u0027. "
                "For complex text, put the JSON value in a small file and use "
                '--param "KEY=$(cat value.json)"'
            )
        lines = [
            f"{item.graph} v{item.number} {item.graph_version_id}"
            for item in result.response.items
        ]
        if result.response.next_cursor is not None:
            lines.append(
                f"Continue with kora launchable-graphs --namespace {ns}{state} "
                f"--limit {limit or '100'} --cursor {result.response.next_cursor}"
            )
        if result.response.items:
            lines.append(
                "Inspect inputs with kora launchable-graphs GRAPH "
                f"--namespace {ns}{state}"
            )
        return "\n".join(lines) or "No active graphs on this page."

    report(
        diagnostics, FINISHED, call, as_json, summary, lambda result: result.document
    )
