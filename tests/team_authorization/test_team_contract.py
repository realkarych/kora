from dataclasses import replace

import pytest
from sqlalchemy import delete, insert

from kora.conformance.authentication import (
    AuthenticationCase,
    authentication_context,
    check_authentication_preserves_principals,
    check_authentication_refusals_are_uniform,
    check_authentication_revalidates_current_authority,
    check_authentication_revocation_is_permanent,
    check_authentication_unavailability_grants_no_authority,
    check_authentication_unexpected_failure_grants_no_authority,
    kora_capture,
)
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import namespace
from kora.db.team_authentication import TeamDirectory, TokenPurpose
from kora.plugins.authentication.oidc_identity import OidcIdentity
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.protocols.authentication import Principal, RequestInfo
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock, fixture_inputs
from tests.plugins.authentication.team import membership

__all__ = ["kora_capture"]


@pytest.mark.asyncio
async def test_team_provider_conformance(
    database: Database, directory: TeamDirectory, kora_capture: Capture
) -> None:
    provider = TeamCredentials(database, directory)
    clock = AuthorityClock()
    ctx = replace(authentication_context(kora_capture), clock=clock)
    baseline = await fixture_inputs(database)

    async def provision(name: str, purpose: TokenPurpose) -> AuthenticationCase:
        identity = OidcIdentity("https://id.example.test", name)
        async with database.transaction() as writer:
            seed = Seeder(writer)
            owner = seed.new_id()
            namespace_id = await seed.namespace("team_" + name)
            await writer.execute(
                insert(directory.identity).values(
                    id=owner,
                    issuer=identity.issuer,
                    subject=identity.subject,
                    enabled=True,
                    **seed.stamps(),
                )
            )
            grant = membership(namespace_id, viewer=True, approve=True)
            await writer.execute(
                insert(directory.membership).values(
                    owner_id=owner, **grant.model_dump(), **seed.stamps()
                )
            )
        token = await provider.issue(
            await provider.browser_owner(identity, ctx), purpose, ctx
        )
        principal = Principal(
            kind="user",
            token_id=token.token_id,
            owner=owner,
            namespaces=(),
            team_grants=(grant,),
            approve=False,
            platform=False,
            runtime=None,
        )
        return AuthenticationCase(RequestInfo("Bearer " + token.value), principal)

    cli = await provision("cli", "cli")
    mcp = await provision("mcp", "mcp")
    changing = await provision("changing", "cli")
    revocable = await provision("revocable", "mcp")
    invalid = await provision("invalid", "mcp")
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(namespace).values(
                id="bad", name="bad", policy_revision=1, policy={}, **seed.stamps()
            )
        )
        await writer.execute(
            insert(directory.membership).values(
                owner_id=invalid.principal.owner,
                **membership("bad", admin=True).model_dump(),
                **seed.stamps(),
            )
        )

    async def change() -> Principal:
        async with database.transaction() as writer:
            await writer.execute(
                delete(directory.membership).where(
                    directory.membership.c.owner_id == changing.principal.owner
                )
            )
        return changing.principal.model_copy(update={"team_grants": ()})

    cases = replace(
        baseline,
        accepted=(cli, mcp),
        rejected=(*baseline.rejected, *(case.request for case in baseline.accepted)),
        changing=changing,
        change_authority=change,
        revocable=revocable,
        unexpected=invalid.request,
    )

    await check_authentication_preserves_principals(provider, cases, ctx)
    await check_authentication_refusals_are_uniform(provider, cases, ctx)
    await check_authentication_revalidates_current_authority(provider, cases, ctx)
    await check_authentication_revocation_is_permanent(provider, cases, ctx)
    await check_authentication_unexpected_failure_grants_no_authority(
        provider, cases, ctx
    )
    await check_authentication_unavailability_grants_no_authority(provider, cases, ctx)
