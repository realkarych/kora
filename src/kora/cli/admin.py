from collections.abc import Mapping

import typer
from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import EXIT_USAGE, report
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import AdminResult
from kora.models.team_admin import (
    AdminAccountCommand,
    AdminIdentitiesCommand,
    AdminMembersCommand,
    AdminTokensCommand,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.admin.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora admin finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _summary_members(result: AdminResult, action: str) -> str:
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


def _summary_account(result: AdminResult) -> str:
    graph = result.document.get("graph")
    if result.document.get("configured") is not True:
        return f"{graph}: unconfigured"
    state = "enabled" if result.document.get("enabled") is True else "disabled"
    return f"{graph}: {state} (revision {result.document.get('revision')})"


def _summary_identity(result: AdminResult, action: str) -> str:
    state = "enabled" if result.document.get("enabled") is True else "disabled"
    verb = "Created" if action == "create" else "Updated"
    return f"{verb} identity {result.document.get('owner_id')} ({state})."


def build_admin_app(
    environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> typer.Typer:
    """Build the thin kora admin CLI command group."""
    app = typer.Typer(
        name="admin",
        help="Team authorization administration commands.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )
    members_app = typer.Typer(
        name="members",
        help="Manage namespace team memberships.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )
    account_app = typer.Typer(
        name="account",
        help="Inspect or update graph accounts.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )
    identities_app = typer.Typer(
        name="identities",
        help="Manage global team identities.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )
    tokens_app = typer.Typer(
        name="tokens",
        help="Manage team credentials.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )

    @members_app.command(name="list", help="List memberships for a namespace.")
    def members_list(
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            ns = read_namespace(environment, namespace)
            try:
                cmd = AdminMembersCommand(action="list", namespace=ns)
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_members(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            lambda result: _summary_members(result, "list"),
            lambda result: result.document,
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
        async def call() -> AdminResult:
            ns = read_namespace(environment, namespace)
            try:
                cmd = AdminMembersCommand(
                    action="set",
                    namespace=ns,
                    owner_id=owner_id,
                    viewer=viewer,
                    operator=operator,
                    editor=editor,
                    admin=admin,
                    transcripts=transcripts,
                    approve=approve,
                )
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_members(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            lambda result: _summary_members(result, "set"),
            lambda result: result.document,
        )

    @members_app.command(name="remove", help="Remove a member from a namespace.")
    def members_remove(
        owner_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            ns = read_namespace(environment, namespace)
            try:
                cmd = AdminMembersCommand(
                    action="remove", namespace=ns, owner_id=owner_id
                )
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_members(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            lambda result: _summary_members(result, "remove"),
            lambda result: result.document,
        )

    @account_app.command(name="show", help="Show the current graph account state.")
    def account_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            ns = read_namespace(environment, namespace)
            try:
                cmd = AdminAccountCommand(action="show", namespace=ns, graph=graph)
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_account(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            _summary_account,
            lambda result: result.document,
        )

    @account_app.command(name="set", help="Enable or disable a graph account.")
    def account_set(
        graph: str,
        enabled: bool = typer.Option(..., "--enabled/--disabled"),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            ns = read_namespace(environment, namespace)
            try:
                cmd = AdminAccountCommand(
                    action="set", namespace=ns, graph=graph, enabled=enabled
                )
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_account(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            _summary_account,
            lambda result: result.document,
        )

    @identities_app.command(name="create", help="Create a team identity.")
    def identities_create(
        issuer: str = typer.Option(..., "--issuer"),
        subject: str = typer.Option(..., "--subject"),
        enabled: bool = typer.Option(True, "--enabled/--disabled"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            try:
                cmd = AdminIdentitiesCommand(
                    action="create",
                    issuer=issuer,
                    subject=subject,
                    enabled=enabled,
                )
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_identities(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            lambda result: _summary_identity(result, "create"),
            lambda result: result.document,
        )

    @identities_app.command(name="set", help="Enable or disable a team identity.")
    def identities_set(
        owner_id: str,
        enabled: bool = typer.Option(..., "--enabled/--disabled"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            try:
                cmd = AdminIdentitiesCommand(
                    action="set", owner_id=owner_id, enabled=enabled
                )
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_identities(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            lambda result: _summary_identity(result, "set"),
            lambda result: result.document,
        )

    @tokens_app.command(name="revoke", help="Revoke a team token as instance admin.")
    def tokens_revoke(
        token_id: str,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        async def call() -> AdminResult:
            try:
                cmd = AdminTokensCommand(action="revoke", token_id=token_id)
            except ValidationError:
                typer.echo("kora: invalid admin arguments", err=True)
                raise typer.Exit(EXIT_USAGE) from None
            settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
            async with settings.client(diagnostics) as client:
                return await client.admin_tokens(cmd)

        report(
            diagnostics,
            FINISHED,
            call,
            as_json,
            lambda _result: "Token revoked.",
            lambda result: result.document,
        )

    app.add_typer(members_app, name="members")
    app.add_typer(account_app, name="account")
    app.add_typer(identities_app, name="identities")
    app.add_typer(tokens_app, name="tokens")
    return app
