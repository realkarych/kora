from collections.abc import Mapping

from pydantic import TypeAdapter, ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_page, check_path_id
from kora.cli.graphs import report
from kora.cli.output import invalid_argument, namespace_option, safe_text
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import CancelledRun, ResolvedRun, RunCancellationPreview
from kora.models.run_cancellation import (
    CancellationCursor,
    CancellationPreview,
    CancelRunRequest,
    ResolveRunRequest,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.cancel.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "run cancellation command finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _ineligible_hint(page: CancellationPreview, preview_command: str) -> str | None:
    if page.cancellable:
        return None
    if page.run_status in ("succeeded", "failed", "cancelled"):
        return "This run has finished and can no longer be cancelled."
    return f"Wait, then preview the run again with {preview_command}."


def _summary(
    result: CancelledRun | RunCancellationPreview, preview_command: str
) -> str:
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
        lines.append(f"Next page with {preview_command} --cursor {page.next_cursor}")
    hint = _ineligible_hint(page, preview_command)
    if hint is not None:
        lines.append(hint)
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
        invalid_argument(
            "use --cursor with --preview, --revision or --reason with apply", as_json
        )

    check_page(namespace, cursor, as_json, cursor_type=TypeAdapter(CancellationCursor))
    preview_command = f"kora cancel {safe_text(run_id)} --preview"
    preview_command += namespace_option(namespace)
    overrides: dict[str, str] = {}

    async def call() -> CancelledRun | RunCancellationPreview:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            expected = revision
            if expected is None:
                page = await client.preview_run_cancellation(ns, run_id, cursor=cursor)
                if preview:
                    return page
                hint = _ineligible_hint(page.response, preview_command)
                if hint is not None:
                    overrides["API006"] = hint
                expected = page.response.revision
            try:
                request = CancelRunRequest(revision=expected, reason=reason)
            except ValidationError:
                invalid_argument(
                    "check revision and reason (2048 characters max)", as_json
                )
            return await client.cancel_run(ns, run_id, request)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: _summary(result, preview_command),
        lambda result: result.document,
        api_overrides=overrides,
        api_hints={
            "API006": "The preview is stale or the run is not cancellable. "
            f"Preview the run again with {preview_command}."
        },
        unknown_hint=f"Check the run with {preview_command} before retrying.",
    )


def resolve_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    retry: bool,
    fail: bool,
    revision: str | None,
    attempt: str | None,
    as_json: bool,
) -> None:
    check_path_id("run_id", run_id, as_json)
    check_namespace(namespace, as_json)
    if retry == fail:
        invalid_argument("Choose exactly one of --retry and --fail.", as_json)

    async def call() -> ResolvedRun:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            expected = revision
            if expected is None:
                expected = (
                    await client.preview_run_cancellation(ns, run_id)
                ).response.revision
            try:
                request = ResolveRunRequest(
                    revision=expected,
                    decision="retry" if retry else "fail",
                    attempt_id=attempt,
                )
            except ValidationError:
                invalid_argument("Check --revision and --attempt.", as_json)
            return await client.resolve_run(ns, run_id, request)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: (
            f"{result.response.attempt_id} failed"
            + (
                f", queued {result.response.next_attempt_id}"
                if result.response.next_attempt_id
                else ""
            )
        ),
        lambda result: result.document,
        api_hints={
            "API006": (
                f"Review kora events {safe_text(run_id)}{namespace_option(namespace)} "
                "for attempt.recovery_required. Verify process exit and any "
                "external effects. "
                f"Check the revision with kora cancel {safe_text(run_id)} --preview"
                f"{namespace_option(namespace)}."
            )
        },
        unknown_hint=f"Check kora events {safe_text(run_id)} before retrying.",
    )
