from httpx import AsyncClient

from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import ConsoleRoutes
from kora.api.console_sessions import ConsoleSessions
from kora.api.routes import RouteName
from kora.api.team_routes import LoginRedirect, TeamRoutes, TokenReceipt
from kora.db.connection import Database
from kora.db.team_authentication import TeamDirectory, TokenPurpose
from kora.plugins.authentication.oidc import LOGIN_LIFETIME, OidcSignIn, OidcUnavailable
from kora.plugins.authentication.oidc_identity import OidcClient, OidcRejected
from kora.plugins.authentication.static_token import credential_digest
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.protocols.authentication import AuthenticationContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import Clock


def _unavailable() -> KoraProtocolError:
    return KoraProtocolError(
        "authentication_unavailable", "Sign-in is unavailable.", True, {}
    )


def team_routes(
    origin: str,
    assets: ConsoleAssets,
    database: Database,
    clock: Clock,
    client: OidcClient,
    transport: AsyncClient,
) -> TeamRoutes:
    if client.redirect_uri != origin + RouteName.OIDC_CALLBACK.value:
        raise ValueError("The sign-in callback must match the HTTPS console.")
    flow = OidcSignIn(client, clock)
    credentials = TeamCredentials(database, TeamDirectory())
    console = ConsoleRoutes(
        origin,
        assets,
        ConsoleSessions(clock),
        credential_digest,
        credentials.authenticate_digest,
        database,
        credentials.authenticate_browser,
    )

    def begin() -> LoginRedirect:
        try:
            redirect = flow.begin()
        except OidcUnavailable:
            raise _unavailable() from None
        return LoginRedirect(
            redirect.location,
            redirect.browser_binding,
            int(LOGIN_LIFETIME.total_seconds()),
        )

    async def finish(
        state: str, binding: str, code: str, ctx: AuthenticationContext
    ) -> str:
        try:
            identity = await flow.finish(
                transport, state=state, browser_binding=binding, code=code
            )
        except OidcRejected:
            raise KoraProtocolError(
                "authentication_rejected", "Authentication is required.", False, {}
            ) from None
        except OidcUnavailable:
            raise _unavailable() from None
        return await credentials.browser_owner(identity, ctx)

    async def issue(
        owner: str, purpose: TokenPurpose, ctx: AuthenticationContext
    ) -> TokenReceipt:
        token = await credentials.issue(owner, purpose, ctx)
        return TokenReceipt(
            token_id=token.token_id,
            purpose=token.purpose,
            token=token.value,
            expires_at=token.expires_at,
        )

    return TeamRoutes(
        credentials,
        console,
        begin,
        finish,
        credentials.list_own,
        issue,
        credentials.revoke_own,
        flow.close,
    )
