from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from typing import Final

from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.migrations import require_installed_schema
from kora.db.team_authentication import (
    ActiveToken,
    Membership,
    TeamDirectory,
    TokenPurpose,
    TokenRegistration,
)
from kora.db.tokens import authentication_errors, authentication_unavailable
from kora.ir.json import JsonObject
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.observability.errors import raise_safe
from kora.plugins.authentication.oidc_identity import OidcIdentity
from kora.plugins.authentication.static_token import credential_digest
from kora.protocols.authentication import (
    AuthenticationCapabilities,
    AuthenticationContext,
    Principal,
    RequestInfo,
    TeamNamespaceGrant,
)
from kora.protocols.errors import KoraProtocolError

COMPONENT: Final = CATALOG.register_component("authentication.team")
OUTCOME: Final = CATALOG.register(
    EventSpec(
        "authentication.team.outcome",
        COMPONENT,
        Level.DEBUG,
        "a team credential operation finished",
        {"operation": FieldKind.STRING, "outcome": FieldKind.STRING},
    )
)


@dataclass(frozen=True, slots=True)
class IssuedToken:
    token_id: str
    purpose: TokenPurpose
    value: str = field(repr=False)
    expires_at: datetime


def _failure(
    ctx: AuthenticationContext, operation: str, error: Exception | None = None
) -> KoraProtocolError:
    code, message = "authentication_rejected", "Authentication is required."
    if error is not None:
        if authentication_unavailable(error):
            code, message = (
                "authentication_unavailable",
                "Authentication is unavailable.",
            )
        else:
            code, message = "authentication_failed", "Authentication failed."
    ctx.logger.emit(OUTCOME, operation=operation, outcome=code)
    return KoraProtocolError(code, message, code == "authentication_unavailable", {})


def _principal(owner: str, token_id: str, grants: tuple[Membership, ...]) -> Principal:
    return Principal.model_validate(
        {
            "kind": "user",
            "owner": owner,
            "token_id": token_id,
            "namespaces": (),
            "team_grants": tuple(
                TeamNamespaceGrant.model_validate(grant, from_attributes=True)
                for grant in grants
            ),
            "approve": False,
            "platform": False,
            "runtime": None,
        }
    )


class TeamCredentials:
    name: str = "team"

    def __init__(self, database: Database, directory: TeamDirectory) -> None:
        require_installed_schema(database)
        self._database = database
        self._directory = directory
        self._errors = authentication_errors(database)
        self.config_schema: JsonObject = {
            "type": "object",
            "additionalProperties": False,
        }

    def capabilities(self) -> AuthenticationCapabilities:
        return AuthenticationCapabilities()

    async def browser_owner(
        self, identity: OidcIdentity, ctx: AuthenticationContext
    ) -> str:
        try:
            async with self._database.read_transaction() as reader:
                await self._directory.require_schema(reader)
                owner = await self._directory.owner(
                    reader, identity.issuer, identity.subject
                )
        except self._errors as error:
            raise_safe(_failure(ctx, "sign_in", error))
        if owner is None:
            raise _failure(ctx, "sign_in")
        ctx.logger.emit(OUTCOME, operation="sign_in", outcome="accepted")
        return owner

    async def authenticate_browser(
        self, owner: str, session_id: str, ctx: AuthenticationContext
    ) -> Principal:
        if not all(
            type(value) is str and is_identifier(value) for value in (owner, session_id)
        ):
            raise _failure(ctx, "session")
        try:
            async with self._database.read_transaction() as reader:
                await self._directory.require_schema(reader)
                grants = await self._directory.browser_grants(reader, owner)
            if grants is None:
                raise _failure(ctx, "session")
            principal = _principal(owner, session_id, grants)
        except self._errors as error:
            raise_safe(_failure(ctx, "session", error))
        ctx.logger.emit(OUTCOME, operation="session", outcome="accepted")
        return principal

    async def list_own(
        self, owner_id: str, cursor: str | None, ctx: AuthenticationContext
    ) -> tuple[ActiveToken, ...]:
        try:
            async with self._database.read_snapshot() as reader:
                await self._directory.require_schema(reader)
                tokens = await self._directory.active_tokens(
                    reader, owner_id, ctx.clock.now(), cursor
                )
        except self._errors as error:
            raise_safe(_failure(ctx, "list", error))
        if tokens is None:
            raise _failure(ctx, "list")
        ctx.logger.emit(OUTCOME, operation="list", outcome="accepted")
        return tokens

    async def issue(
        self,
        owner_id: str,
        purpose: TokenPurpose,
        ctx: AuthenticationContext,
    ) -> IssuedToken:
        if type(owner_id) is not str or not is_identifier(owner_id):
            raise _failure(ctx, "issue")
        created = ctx.clock.now()
        expires_at = created + timedelta(hours=8)
        value = token_urlsafe(32)
        registration = TokenRegistration(
            IdentifierGenerator(ctx.clock.now).new(),
            purpose,
            sha256(value.encode("ascii")).hexdigest(),
            created,
            expires_at,
        )
        try:
            async with self._database.transaction() as writer:
                await self._directory.require_schema(writer)
                owner = await self._directory.register(writer, owner_id, registration)
        except self._errors as error:
            raise_safe(_failure(ctx, "issue", error))
        if owner is None:
            raise _failure(ctx, "issue")
        ctx.logger.emit(OUTCOME, operation="issue", outcome="accepted")
        return IssuedToken(registration.token_id, purpose, value, expires_at)

    async def authenticate(
        self, request: RequestInfo, ctx: AuthenticationContext
    ) -> Principal:
        digest = credential_digest(request)
        if digest is None:
            raise _failure(ctx, "authenticate")
        return await self.authenticate_digest(digest, ctx)

    async def authenticate_digest(
        self, digest: str, ctx: AuthenticationContext
    ) -> Principal:
        try:
            async with self._database.read_transaction() as reader:
                await self._directory.require_schema(reader)
                authority = await self._directory.authority(reader, digest)
            if authority is None or ctx.clock.now() >= authority.expires_at:
                raise _failure(ctx, "authenticate")
            principal = _principal(
                authority.owner_id, authority.token_id, authority.grants
            )
        except self._errors as error:
            raise_safe(_failure(ctx, "authenticate", error))
        ctx.logger.emit(OUTCOME, operation="authenticate", outcome="accepted")
        return principal

    async def revoke(self, token_id: str, ctx: AuthenticationContext) -> None:
        await self._revoke(token_id, ctx, None)

    async def revoke_own(
        self, owner_id: str, token_id: str, ctx: AuthenticationContext
    ) -> None:
        if type(owner_id) is not str or not is_identifier(owner_id):
            raise _failure(ctx, "revoke")
        await self._revoke(token_id, ctx, owner_id)

    async def _revoke(
        self, token_id: str, ctx: AuthenticationContext, owner_id: str | None
    ) -> None:
        if type(token_id) is not str or not is_identifier(token_id):
            raise _failure(ctx, "revoke", ValueError())
        try:
            async with self._database.transaction() as writer:
                await self._directory.require_schema(writer)
                await self._directory.revoke(
                    writer, token_id, ctx.clock.now(), owner_id=owner_id
                )
        except self._errors as error:
            raise_safe(_failure(ctx, "revoke", error))
        ctx.logger.emit(OUTCOME, operation="revoke", outcome="completed")
