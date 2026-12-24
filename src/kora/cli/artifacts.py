from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.cli.output import human_json, safe_text
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import (
    ListedArtifactLineage,
    ListedArtifacts,
    SavedArtifactDetail,
)
from kora.models.artifacts import (
    ArtifactDetail,
    ArtifactPage,
    ArtifactSummary,
    LineageDirection,
    LineagePage,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.identity import instant_wire

ARTIFACTS_FINISHED = CATALOG.register(
    EventSpec(
        "cli.artifacts.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora artifacts finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)
ARTIFACT_FINISHED = CATALOG.register(
    EventSpec(
        "cli.artifact.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora artifact finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)
LINEAGE_FINISHED = CATALOG.register(
    EventSpec(
        "cli.lineage.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora lineage finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _producer(item: ArtifactSummary) -> str:
    step = f"node={safe_text(item.node_path)} " if item.node_path else ""
    return step + item.node_instance_id


def format_artifact_page(page: ArtifactPage) -> str:
    """Format a page of artifact summaries for human-readable CLI output."""
    lines: list[str] = []
    for item in page.items:
        lines.append(
            f"{instant_wire(item.created_at)} {item.id} {safe_text(item.output_name)} "
            f"{safe_text(item.type_name)} {item.size}B {safe_text(item.payload_state)} "
            f"{item.digest[:12]} {_producer(item)}"
        )
    if page.next_cursor is not None:
        lines.append(f"Next cursor {page.next_cursor}")
    return "\n".join(lines) if lines else "No artifacts."


def format_artifact_detail(detail: ArtifactDetail) -> str:
    """Format an artifact detail record for human-readable CLI output."""
    name = safe_text(detail.type_name)
    lines = [
        f"{detail.id} ({safe_text(detail.output_name)}: {name})",
        f"Run  {detail.run_id}",
        *([f"Step  {detail.node_path}"] if detail.node_path else []),
        f"Node  {detail.node_instance_id}",
        f"Attempt  {detail.attempt_id or 'none'}",
        f"Status  {detail.status} ({safe_text(detail.payload_state)}, {detail.size}B)",
        f"Created  {instant_wire(detail.created_at)}",
        f"Updated  {instant_wire(detail.updated_at)}",
    ]
    if detail.worker_id is not None:
        lines.append(f"Worker  {safe_text(detail.worker_id)}")
    if detail.preview_redacted:
        lines.append("Preview  redacted (transcripts access required)")
    elif detail.preview_truncated:
        lines.append(f"Preview  truncated ({detail.preview_source})")
    elif detail.preview_source is not None:
        lines.append(f"Preview ({detail.preview_source})  {human_json(detail.preview)}")
    else:
        lines.append(f"Preview: not recorded for {name} artifacts")
    lines.extend(
        [
            f"Digest  {detail.digest}",
            f"Payload digest  {detail.payload_digest}",
            f"Contract digest  {detail.contract_digest}",
        ]
    )
    if detail.image_digest is not None:
        lines.append(f"Image digest  {safe_text(detail.image_digest)}")
    return "\n".join(lines)


def format_lineage_page(page: LineagePage) -> str:
    """Format a page of artifact lineage edges for human-readable CLI output."""
    arrow = "<-" if page.direction == "upstream" else "->"
    lines = [
        (
            f"{page.artifact_id} {arrow} {edge.artifact.id} "
            f"[{safe_text(edge.input_name)}] ({safe_text(edge.relation)}) "
            f"{safe_text(edge.artifact.output_name)} "
            f"{safe_text(edge.artifact.type_name)} {_producer(edge.artifact)}"
        )
        for edge in page.items
    ]
    if page.next_cursor is not None:
        lines.append(f"Next cursor {page.next_cursor}")
    if not lines:
        return (
            "No lineage edges. For a failed run, check kora inputs <run_id> "
            "and kora artifacts <run_id> for missing IDs and saved summaries."
        )
    return "\n".join(lines)


def artifacts_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    limit: str | None,
    cursor: str | None,
    as_json: bool,
) -> None:
    """Run `kora artifacts` against the configured HTTP API."""

    check_path_id("run_id", run_id, as_json)
    check_namespace(namespace, as_json)

    async def call() -> ListedArtifacts:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.list_run_artifacts(
                resolved_namespace,
                run_id,
                limit=limit,
                cursor=cursor,
            )

    report(
        diagnostics,
        ARTIFACTS_FINISHED,
        call,
        as_json,
        lambda result: format_artifact_page(result.response),
        lambda result: result.document,
    )


def artifact_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    artifact_id: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    """Run `kora artifact` against the configured HTTP API."""

    check_path_id("artifact_id", artifact_id, as_json)

    async def call() -> SavedArtifactDetail:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.get_artifact(resolved_namespace, artifact_id)

    report(
        diagnostics,
        ARTIFACT_FINISHED,
        call,
        as_json,
        lambda result: format_artifact_detail(result.response),
        lambda result: result.document,
    )


def lineage_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    artifact_id: str,
    direction: LineageDirection,
    namespace: str | None,
    limit: str | None,
    cursor: str | None,
    as_json: bool,
) -> None:
    """Run `kora lineage` against the configured HTTP API."""

    check_path_id("artifact_id", artifact_id, as_json)
    check_namespace(namespace, as_json)

    async def call() -> ListedArtifactLineage:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.get_artifact_lineage(
                resolved_namespace,
                artifact_id,
                direction=direction,
                limit=limit,
                cursor=cursor,
            )

    report(
        diagnostics,
        LINEAGE_FINISHED,
        call,
        as_json,
        lambda result: format_lineage_page(result.response),
        lambda result: result.document,
    )
