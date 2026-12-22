from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

import typer

from kora.cli.app import CLI_COMPONENT
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

if TYPE_CHECKING:
    from kora.client.transport import AdminResult
    from kora.models.team_admin import (
        AdminAccountCommand,
        AdminIdentitiesCommand,
        AdminMembersCommand,
        AdminTokensCommand,
    )

    AdminCommand = (
        AdminMembersCommand
        | AdminAccountCommand
        | AdminIdentitiesCommand
        | AdminTokensCommand
    )


FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.admin.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora admin finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _summary_members(result: "AdminResult", action: str) -> str:
    if action == "list":
        rows = result.document.get("members")
        if not isinstance(rows, list):
            return "Members listed."
        if not rows:
            return "No members."
        lines: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            flags = [
                name
                for name in (
                    "viewer",
                    "operator",
                    "editor",
                    "admin",
                    "transcripts",
                    "approve",
                )
                if row.get(name) is True
            ]
            state = "enabled" if row.get("enabled") is True else "disabled"
            lines.append(f"{row.get('owner_id')} {state} {','.join(flags) or 'none'}")
        return "\n".join(lines)
    if action == "remove":
        return f"Removed membership for {result.document.get('owner_id')}."
    return f"Updated membership for {result.document.get('owner_id')}."


def _summary_account(result: "AdminResult") -> str:
    graph = result.document.get("graph")
    if result.document.get("configured") is not True:
        return f"{graph}: unconfigured"
    state = "enabled" if result.document.get("enabled") is True else "disabled"
    return f"{graph}: {state} (revision {result.document.get('revision')})"


def _summary_identity(result: "AdminResult", action: str) -> str:
    state = "enabled" if result.document.get("enabled") is True else "disabled"
    verb = "Created" if action == "create" else "Updated"
    return f"{verb} identity {result.document.get('owner_id')} ({state})."


def _group(name: str, help_text: str) -> typer.Typer:
    return typer.Typer(
        name=name,
        help=help_text,
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )


def build_admin_app(
    environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> typer.Typer:
    """Register the team administration commands."""
    app = _group("admin", "Team authorization administration commands.")
    members_app = _group("members", "Manage namespace team memberships.")
    account_app = _group("account", "Inspect or update graph accounts.")
    identities_app = _group("identities", "Manage global team identities.")
    tokens_app = _group("tokens", "Manage team credentials.")

    def resolve_namespace(option: str | None) -> str:
        from kora.client.settings import read_namespace

        return read_namespace(environment, option)

    def execute(
        build: Callable[[], "AdminCommand"],
        as_json: bool,
        summary: Callable[["AdminResult"], str],
    ) -> None:
        from pydantic import ValidationError

        from kora.cli.graphs import EXIT_USAGE, report
        from kora.client.settings import CLI_CREDENTIAL_VARIABLE, read_client_settings
        from kora.models.team_admin import (
            AdminAccountCommand,
            AdminIdentitiesCommand,
            AdminMembersCommand,
        )

        async def call() -> "AdminResult":
            try:
                command = build()
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                if isinstance(command, AdminMembersCommand):
                    return await client.admin_members(command)
                if isinstance(command, AdminAccountCommand):
                    return await client.admin_account(command)
                if isinstance(command, AdminIdentitiesCommand):
                    return await client.admin_identities(command)
                return await client.admin_tokens(command)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            summary,
            lambda result: result.document,
        )

    @members_app.command(name="list", help="List memberships for a namespace.")
    def members_list(
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminMembersCommand

        execute(
            lambda: AdminMembersCommand(
                action="list", namespace=resolve_namespace(namespace)
            ),
            as_json,
            lambda result: _summary_members(result, "list"),
        )

    @members_app.command(name="set", help="Set membership flags for a member.")
    def members_set(
        owner_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        viewer: bool = typer.Option(False, "--viewer/--no-viewer"),
        operator: bool = typer.Option(False, "--operator/--no-operator"),
        editor: bool = typer.Option(False, "--editor/--no-editor"),
        admin: bool = typer.Option(False, "--admin/--no-admin"),
        transcripts: bool = typer.Option(False, "--transcripts/--no-transcripts"),
        approve: bool = typer.Option(False, "--approve/--no-approve"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminMembersCommand

        execute(
            lambda: AdminMembersCommand(
                action="set",
                namespace=resolve_namespace(namespace),
                owner_id=owner_id,
                viewer=viewer,
                operator=operator,
                editor=editor,
                admin=admin,
                transcripts=transcripts,
                approve=approve,
            ),
            as_json,
            lambda result: _summary_members(result, "set"),
        )

    @members_app.command(name="remove", help="Remove a member from a namespace.")
    def members_remove(
        owner_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminMembersCommand

        execute(
            lambda: AdminMembersCommand(
                action="remove",
                namespace=resolve_namespace(namespace),
                owner_id=owner_id,
            ),
            as_json,
            lambda result: _summary_members(result, "remove"),
        )

    @account_app.command(name="show", help="Show the current graph account state.")
    def account_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminAccountCommand

        execute(
            lambda: AdminAccountCommand(
                action="show", namespace=resolve_namespace(namespace), graph=graph
            ),
            as_json,
            _summary_account,
        )

    @account_app.command(name="set", help="Enable or disable a graph account.")
    def account_set(
        graph: str,
        enabled: bool = typer.Option(..., "--enabled/--disabled"),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminAccountCommand

        execute(
            lambda: AdminAccountCommand(
                action="set",
                namespace=resolve_namespace(namespace),
                graph=graph,
                enabled=enabled,
            ),
            as_json,
            _summary_account,
        )

    @identities_app.command(name="create", help="Create a team identity.")
    def identities_create(
        issuer: str = typer.Option(..., "--issuer"),
        subject: str = typer.Option(..., "--subject"),
        enabled: bool = typer.Option(True, "--enabled/--disabled"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminIdentitiesCommand

        execute(
            lambda: AdminIdentitiesCommand(
                action="create",
                issuer=issuer,
                subject=subject,
                enabled=enabled,
            ),
            as_json,
            lambda result: _summary_identity(result, "create"),
        )

    @identities_app.command(name="set", help="Enable or disable a team identity.")
    def identities_set(
        owner_id: str,
        enabled: bool = typer.Option(..., "--enabled/--disabled"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminIdentitiesCommand

        execute(
            lambda: AdminIdentitiesCommand(
                action="set", owner_id=owner_id, enabled=enabled
            ),
            as_json,
            lambda result: _summary_identity(result, "set"),
        )

    @tokens_app.command(name="revoke", help="Revoke a team token as instance admin.")
    def tokens_revoke(
        token_id: str,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.models.team_admin import AdminTokensCommand

        execute(
            lambda: AdminTokensCommand(action="revoke", token_id=token_id),
            as_json,
            lambda _result: "Token revoked.",
        )

    app.add_typer(members_app, name="members")
    app.add_typer(account_app, name="account")
    app.add_typer(identities_app, name="identities")
    app.add_typer(tokens_app, name="tokens")
    return app
