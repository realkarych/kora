from dataclasses import replace

import pytest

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
from kora.protocols.authentication import Principal
from tests.plugins.authentication.support import fixture_inputs
from tests.plugins.authentication.team import (
    LocalTeamAuthenticator,
    membership,
    team_user,
)

__all__ = ["kora_capture"]


@pytest.mark.asyncio
async def test_local_team_identities_follow_authentication_contract(
    database: Database, kora_capture: Capture
) -> None:
    provider = LocalTeamAuthenticator(database)
    ctx = authentication_context(kora_capture)
    inputs = await fixture_inputs(database)

    def assign(case: AuthenticationCase) -> AuthenticationCase:
        user = case.principal
        grant = membership(user.namespaces[0].namespace_id, viewer=True)
        provider.memberships[user.owner] = (grant,)
        return replace(case, principal=team_user(user, grant))

    async def revoke_access() -> Principal:
        identity = inputs.changing.principal
        del provider.memberships[identity.owner]
        return team_user(identity)

    user, worker = inputs.accepted
    cases = replace(
        inputs,
        accepted=(assign(user), worker),
        changing=assign(inputs.changing),
        change_authority=revoke_access,
        revocable=assign(inputs.revocable),
    )

    await check_authentication_preserves_principals(provider, cases, ctx)
    await check_authentication_refusals_are_uniform(provider, cases, ctx)
    await check_authentication_revalidates_current_authority(provider, cases, ctx)
    await check_authentication_revocation_is_permanent(provider, cases, ctx)
    await check_authentication_unexpected_failure_grants_no_authority(
        provider, cases, ctx
    )
    await check_authentication_unavailability_grants_no_authority(provider, cases, ctx)
