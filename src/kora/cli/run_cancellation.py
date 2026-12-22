from collections.abc import Mapping

import typer
from pydantic import TypeAdapter, ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_page, check_path_id
from kora.cli.graphs import EXIT_USAGE, report
from kora.cli.output import safe_text
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import CancelledRun, RunCancellationPreview
from kora.models.run_cancellation import CancellationCursor, CancelRunRequest
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED_HINT = "This run has finished and can no longer be cancelled."
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
FINISHED = CATALOG.register(
    EventSpec(
        "cli.cancel.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "run cancellation command finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _summary(result: CancelledRun | RunCancellationPreview) -> str:
    if isinstance(result, CancelledRun):
        receipt = result.response
        noun = "attempt" if receipt.outstanding_attempts == 1 else "attempts"
        return (
            f"{receipt.run_id} {receipt.status} "
            f"({receipt.outstanding_attempts} outstanding {noun})"
        )
    page = result.response
    eligibility = "cancellable" if page.cancellable else "not cancellable"
    lines = [
        f"{page.run_id} {page.run_status} ({eligibility})",
        f"Affected nodes {page.affected_nodes}, attempts {page.affected_attempts}",
        f"Outstanding attempts {page.outstanding_attempts}",
        f"Revision {page.revision}",
        *page.node_ids,
        *page.attempt_ids,
    ]
    if page.next_cursor:
        lines.append(
            f"Next page with kora cancel {safe_text(page.run_id)} "
            f"--preview --cursor {page.next_cursor}"
        )
    if page.run_status in TERMINAL_STATUSES:
        lines.append(FINISHED_HINT)
    return "\n".join(lines)


def cancel_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    preview: bool,
    cursor: str | None,
    revision: str | None,
    reason: str | None,
    as_json: bool,
) -> None:
    check_path_id("run_id", run_id, as_json)
    if (preview and (reason is not None or revision is not None)) or (
        cursor is not None and not preview
    ):
        typer.echo(
            "kora: use --cursor with --preview, --revision or --reason with apply",
            err=True,
        )
        raise typer.Exit(EXIT_USAGE)

    check_page(namespace, cursor, as_json, cursor_type=TypeAdapter(CancellationCursor))
    preview_command = f"kora cancel {safe_text(run_id)} --preview"
    hints = {
        "API006": "The preview is stale or the run is not cancellable. "
        f"Preview the run again with {preview_command}."
    }

    async def call() -> CancelledRun | RunCancellationPreview:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            expected = revision
            if expected is None:
                page = await client.preview_run_cancellation(ns, run_id, cursor=cursor)
                if preview:
                    return page
                if page.response.run_status in TERMINAL_STATUSES:
                    hints["API006"] = FINISHED_HINT
                expected = page.response.revision
            try:
                request = CancelRunRequest(revision=expected, reason=reason)
            except ValidationError:
                typer.echo(
                    "kora: check revision and reason (2048 characters max)", err=True
                )
                raise typer.Exit(EXIT_USAGE) from None
            return await client.cancel_run(ns, run_id, request)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        _summary,
        lambda result: result.document,
        api_hints=hints,
        unknown_hint=f"Check the run with {preview_command} before retrying.",
    )
