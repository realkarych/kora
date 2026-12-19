import json
from collections.abc import Callable, Coroutine
from typing import cast

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import report
from kora.ir.json import JsonObject
from kora.models.artifacts import (
    ArtifactDetail,
    ArtifactPage,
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


def _as_document(model: ArtifactPage | ArtifactDetail | LineagePage) -> JsonObject:
    return cast("JsonObject", model.model_dump(mode="json"))


def format_artifact_page(page: ArtifactPage) -> str:
    """Format a page of artifact summaries for human-readable CLI output."""
    lines = [
        (
            f"{instant_wire(item.created_at)} {item.id} {item.output_name} "
            f"{item.type_name} {item.size}B {item.payload_state} {item.digest[:12]}"
        )
        for item in page.items
    ]
    if page.next_cursor is not None:
        lines.append(f"Next cursor {page.next_cursor}")
    return "\n".join(lines) if lines else "No artifacts."


def format_artifact_detail(detail: ArtifactDetail) -> str:
    """Format an artifact detail record for human-readable CLI output."""
    lines = [
        f"{detail.id} ({detail.output_name}: {detail.type_name})",
        f"Run  {detail.run_id}",
        f"Node  {detail.node_instance_id}",
        f"Attempt  {detail.attempt_id or 'none'}",
        f"Status  {detail.status} ({detail.payload_state}, {detail.size}B)",
        f"Digest  {detail.digest}",
        f"Payload digest  {detail.payload_digest}",
        f"Contract digest  {detail.contract_digest}",
        f"Created  {instant_wire(detail.created_at)}",
        f"Updated  {instant_wire(detail.updated_at)}",
    ]
    if detail.worker_id is not None:
        lines.append(f"Worker  {detail.worker_id}")
    if detail.image_digest is not None:
        lines.append(f"Image digest  {detail.image_digest}")
    if detail.preview_redacted:
        lines.append("Preview  redacted (transcripts access required)")
    elif detail.preview_truncated:
        lines.append(f"Preview  truncated ({detail.preview_source})")
    elif detail.preview_source is not None:
        lines.append(
            f"Preview ({detail.preview_source})  "
            f"{json.dumps(detail.preview, ensure_ascii=False)}"
        )
    else:
        lines.append("Preview  none")
    return "\n".join(lines)


def format_lineage_page(page: LineagePage) -> str:
    """Format a page of artifact lineage edges for human-readable CLI output."""
    arrow = "<-" if page.direction == "upstream" else "->"
    lines = [
        (
            f"{page.artifact_id} {arrow} {edge.artifact.id} "
            f"[{edge.input_name}] ({edge.relation}) "
            f"{edge.artifact.output_name} {edge.artifact.type_name}"
        )
        for edge in page.items
    ]
    if page.next_cursor is not None:
        lines.append(f"Next cursor {page.next_cursor}")
    return "\n".join(lines) if lines else "No lineage edges."


def artifacts_command(
    diagnostics: ProcessDiagnostics,
    call: Callable[[], Coroutine[None, None, ArtifactPage]],
    as_json: bool,
) -> None:
    """Execute the artifact listing CLI operation and render output."""
    report(
        diagnostics,
        ARTIFACTS_FINISHED,
        call,
        as_json,
        format_artifact_page,
        _as_document,
    )


def artifact_command(
    diagnostics: ProcessDiagnostics,
    call: Callable[[], Coroutine[None, None, ArtifactDetail]],
    as_json: bool,
) -> None:
    """Execute the artifact detail CLI operation and render output."""
    report(
        diagnostics,
        ARTIFACT_FINISHED,
        call,
        as_json,
        format_artifact_detail,
        _as_document,
    )


def lineage_command(
    diagnostics: ProcessDiagnostics,
    call: Callable[[], Coroutine[None, None, LineagePage]],
    as_json: bool,
) -> None:
    """Execute the artifact lineage CLI operation and render output."""
    report(
        diagnostics,
        LINEAGE_FINISHED,
        call,
        as_json,
        format_lineage_page,
        _as_document,
    )
