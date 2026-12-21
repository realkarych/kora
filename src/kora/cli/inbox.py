import json
from collections.abc import Mapping
from typing import cast

import typer
from pydantic import TypeAdapter, ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_page
from kora.cli.graphs import EXIT_USAGE, report
from kora.cli.output import invalid_argument
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import (
    BoundInboxPageResult,
    BoundInboxReceiptResult,
    BoundInboxReviewResult,
    InboxResult,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.inbox import BoundApprovalFilter, BoundInboxAnswer, InboxAnswer, Key

INBOX_HINTS = {
    "API001": "Inbox requires a team installation "
    "(and commit-bound review routes for bound-inbox)."
}

FINISHED = CATALOG.register(
    EventSpec(
        "cli.inbox.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "Inbox request finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def inbox_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    item: str | None,
    cursor: str | None,
    as_json: bool,
    reply: tuple[str, str, str] | None = None,
) -> None:
    if item is not None and cursor is not None:
        typer.echo("kora: a cursor applies only to the list", err=True)
        raise typer.Exit(EXIT_USAGE)
    answer = None
    if reply is not None:
        try:
            answer = InboxAnswer.model_validate(
                dict(zip(("revision", "decision", "comments"), reply, strict=True))
            )
        except ValidationError:
            typer.echo(
                "kora: check revision, decision and comments (2048 characters max)",
                err=True,
            )
            raise typer.Exit(EXIT_USAGE) from None

    check_page(namespace, None, cursor, as_json, cursor_type=TypeAdapter(Key))

    async def call() -> InboxResult:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.inbox(ns, item, cursor=cursor, answer=answer)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: json.dumps(result.document, indent=2),
        lambda result: result.document,
        api_hints=INBOX_HINTS,
    )


BOUND_STATUSES: frozenset[str] = frozenset(
    {"pending", "approved", "rejected", "expired", "invalidated", "all"}
)


def bound_inbox_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    item: str | None,
    cursor: str | None,
    status: str | None,
    as_json: bool,
    reply: tuple[str, str, str] | None = None,
) -> None:
    """List, inspect, or respond to commit-bound Inbox approvals."""
    if item is not None and (cursor is not None or status is not None):
        typer.echo("kora: cursor and status apply only to the list", err=True)
        raise typer.Exit(EXIT_USAGE)
    if status is not None and status not in BOUND_STATUSES:
        invalid_argument(
            "invalid bound approval status filter (--status)",
            as_json,
            details={
                "field_path": "status",
                "rule": "invalid_status",
                "expected": "pending, approved, rejected, expired, invalidated or all",
            },
        )
    resolved_status = None if status is None else cast(BoundApprovalFilter, status)
    answer: BoundInboxAnswer | None = None
    if reply is not None:
        if item is None:
            typer.echo("kora: an item ID is required to respond", err=True)
            raise typer.Exit(EXIT_USAGE)
        try:
            answer = BoundInboxAnswer.model_validate(
                dict(zip(("revision", "decision", "comments"), reply, strict=True))
            )
        except ValidationError:
            typer.echo(
                "kora: check revision, decision and comments (2048 characters max)",
                err=True,
            )
            raise typer.Exit(EXIT_USAGE) from None

    check_page(namespace, None, cursor, as_json, cursor_type=TypeAdapter(Key))

    async def call() -> (
        BoundInboxPageResult | BoundInboxReviewResult | BoundInboxReceiptResult
    ):
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            if item is None:
                return await client.list_bound_inbox(
                    ns, cursor=cursor, status=resolved_status
                )
            if answer is None:
                return await client.get_bound_inbox_item(ns, item)
            return await client.respond_bound_inbox(ns, item, answer)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: json.dumps(result.document, indent=2),
        lambda result: result.document,
        api_hints=INBOX_HINTS,
    )
