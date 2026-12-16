from kora.db.connection import Database
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import (
    AuthenticationContext,
    Principal,
    TeamNamespaceGrant,
)


def membership(
    namespace_id: str,
    *,
    viewer: bool = False,
    operator: bool = False,
    editor: bool = False,
    admin: bool = False,
    transcripts: bool = False,
    approve: bool = False,
) -> TeamNamespaceGrant:
    return TeamNamespaceGrant(
        namespace_id=namespace_id,
        viewer=viewer,
        operator=operator,
        editor=editor,
        admin=admin,
        transcripts=transcripts,
        approve=approve,
    )


def team_user(identity: Principal, *grants: TeamNamespaceGrant) -> Principal:
    return Principal(
        kind="user",
        owner=identity.owner,
        token_id=identity.token_id,
        namespaces=(),
        team_grants=grants,
        approve=False,
        platform=False,
        runtime=None,
    )


class LocalTeamAuthenticator(StaticTokenAuthenticator):
    def __init__(self, database: Database) -> None:
        super().__init__({}, database)
        self.memberships: dict[str, tuple[TeamNamespaceGrant, ...]] = {}

    async def authenticate_digest(
        self, digest: str, ctx: AuthenticationContext
    ) -> Principal:
        identity = await super().authenticate_digest(digest, ctx)
        if identity.kind == "service":
            return identity
        return team_user(identity, *self.memberships.get(identity.owner, ()))
