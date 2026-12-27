import asyncio
import json
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import pytest
from sqlalchemy import delete, insert, select, update

from kora.conformance.authentication import authentication_context, kora_capture
from kora.conformance.capture import Capture
from kora.db.connection import SQLITE_READERS, Database, Dialect
from kora.db.tables import namespace
from kora.db.team_authentication import MAX_MEMBERSHIPS, TeamDirectory
from kora.engine.authorization import NamespaceOperation, authorized_namespace_ids
from kora.plugins.authentication.oidc_identity import OidcIdentity
from kora.plugins.authentication.team_credentials import IssuedToken, TeamCredentials
from kora.protocols.authentication import RequestInfo
from kora.protocols.errors import KoraProtocolError
from tests.db.closing import ConnectionLedger
from tests.db.seed import START, Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.support.event_loop import turn

__all__ = ["kora_capture"]

PERSON = OidcIdentity("https://id.example.test/Acme", "Some-User")
EXPIRY = START + timedelta(hours=8)


async def seed_owner(
    database: Database, directory: TeamDirectory, *, enabled: bool = True
) -> tuple[str, str, str]:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        owner = seed.new_id()
        await writer.execute(
            insert(directory.identity).values(
                id=owner,
                issuer=PERSON.issuer,
                subject=PERSON.subject,
                enabled=enabled,
                **seed.stamps(),
            )
        )
        one, two = await seed.namespace("one"), await seed.namespace("two")
        for namespace_id in (two, one):
            await writer.execute(
                insert(directory.membership).values(
                    owner_id=owner,
                    namespace_id=namespace_id,
                    viewer=namespace_id == one,
                    operator=namespace_id == two,
                    editor=False,
                    admin=False,
                    approve=namespace_id == two,
                    transcripts=True,
                    **seed.stamps(),
                )
            )
        return owner, one, two


def bearer(token: IssuedToken) -> RequestInfo:
    return RequestInfo("Bearer " + token.value)


def assert_rejected(error: KoraProtocolError) -> None:
    assert error.code == "authentication_rejected"
    assert not error.retryable
    assert error.details == {}
    assert error.__context__ is None
    assert error.__cause__ is None


@pytest.mark.asyncio
async def test_team_tokens_are_independent_and_only_digests_are_persisted(
    database: Database, directory: TeamDirectory, kora_capture: Capture
) -> None:
    owner, _, _ = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    clock = AuthorityClock()
    ctx = replace(authentication_context(kora_capture), clock=clock)
    ledger = ConnectionLedger(database)

    cli = await provider.issue(owner, "cli", ctx)
    mcp = await provider.issue(owner, "mcp", ctx)
    await provider.revoke(cli.token_id, ctx)
    clock.moment += timedelta(minutes=1)
    await provider.revoke(cli.token_id, ctx)
    clock.moment = START
    with pytest.raises(KoraProtocolError) as rejected:
        await provider.authenticate(bearer(cli), ctx)
    active = await provider.authenticate(bearer(mcp), ctx)
    async with database.read_transaction() as reader:
        rows = (
            await reader.execute(
                select(directory.token).order_by(directory.token.c.purpose)
            )
        ).all()
    diagnostics = json.dumps(kora_capture.finish())

    assert_rejected(rejected.value)
    assert cli.value != mcp.value
    assert cli.token_id != mcp.token_id
    assert active.owner == owner
    assert active.token_id == mcp.token_id
    assert active.kind == "user"
    assert active.runtime is None
    assert not active.platform
    assert not active.approve
    assert not active.namespaces
    assert len(rows) == 2
    assert rows[0].revoked_at == START
    assert rows[1].revoked_at is None
    for token, row in zip((cli, mcp), rows, strict=True):
        assert token.purpose == row.purpose
        assert token.token_id == row.id
        assert token.expires_at == row.expires_at == EXPIRY
        assert row.owner_id == owner
        assert row.digest == sha256(token.value.encode("ascii")).hexdigest()
        assert token.value not in repr(token) + repr(rows) + diagnostics
        assert row.digest not in diagnostics
    assert PERSON.issuer not in diagnostics
    assert PERSON.subject not in diagnostics
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh", [False, True])
async def test_every_request_uses_current_roles_in_the_exact_namespace(
    database: Database, directory: TeamDirectory, kora_capture: Capture, fresh: bool
) -> None:
    owner, one, two = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock())
    token = await provider.issue(owner, "mcp", ctx)
    request = replace(bearer(token), requires_current_authority=fresh)
    membership = directory.membership

    original = await provider.authenticate(request, ctx)
    async with database.transaction() as writer:
        await writer.execute(
            update(membership)
            .where(membership.c.namespace_id == one)
            .values(transcripts=False, operator=True)
        )
        await writer.execute(delete(membership).where(membership.c.namespace_id == two))
    changed = await provider.authenticate(request, ctx)
    async with database.transaction() as writer:
        await writer.execute(delete(membership).where(membership.c.owner_id == owner))
    removed = await provider.authenticate(request, ctx)

    assert original.owner == changed.owner == removed.owner == owner
    assert authorized_namespace_ids(original, NamespaceOperation.READ) == (one,)
    assert authorized_namespace_ids(original, NamespaceOperation.RESULT) == (one,)
    assert authorized_namespace_ids(original, NamespaceOperation.START) == (two,)
    assert authorized_namespace_ids(original, NamespaceOperation.APPROVE) == (two,)
    assert authorized_namespace_ids(changed, NamespaceOperation.READ) == (one,)
    assert authorized_namespace_ids(changed, NamespaceOperation.START) == (one,)
    assert not authorized_namespace_ids(changed, NamespaceOperation.RESULT)
    assert not authorized_namespace_ids(changed, NamespaceOperation.APPROVE)
    for operation in NamespaceOperation:
        assert not authorized_namespace_ids(removed, operation)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        OidcIdentity(PERSON.issuer + "/", PERSON.subject),
        OidcIdentity(PERSON.issuer.lower(), PERSON.subject),
        OidcIdentity(PERSON.issuer, PERSON.subject.lower()),
        OidcIdentity(PERSON.issuer, "unrelated@example.test"),
    ],
)
async def test_sign_in_requires_exact_preprovisioned_identity(
    database: Database,
    directory: TeamDirectory,
    kora_capture: Capture,
    identity: OidcIdentity,
) -> None:
    owner, _, _ = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock())

    with pytest.raises(KoraProtocolError) as rejection:
        await provider.browser_owner(identity, ctx)
    async with database.read_transaction() as reader:
        owners = (await reader.execute(select(directory.identity.c.id))).scalars().all()
        tokens = (await reader.execute(select(directory.token.c.id))).scalars().all()

    assert_rejected(rejection.value)
    assert owners == [owner]
    assert not tokens


@pytest.mark.asyncio
async def test_disabling_identity_prevents_issuance_and_use(
    database: Database, directory: TeamDirectory, kora_capture: Capture
) -> None:
    owner, _, _ = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock())
    token = await provider.issue(owner, "cli", ctx)

    async with database.transaction() as writer:
        await writer.execute(
            update(directory.identity)
            .where(directory.identity.c.id == owner)
            .values(enabled=False)
        )
    with pytest.raises(KoraProtocolError) as authentication:
        await provider.authenticate(bearer(token), ctx)
    with pytest.raises(KoraProtocolError) as issuance:
        await provider.issue(owner, "mcp", ctx)
    with pytest.raises(KoraProtocolError) as listing:
        await provider.list_own(owner, None, ctx)

    assert_rejected(authentication.value)
    assert_rejected(issuance.value)
    assert_rejected(listing.value)


@pytest.mark.asyncio
async def test_expiry_and_shutdown_release_the_read(
    database: Database, directory: TeamDirectory, kora_capture: Capture
) -> None:
    ledger = ConnectionLedger(database)
    owner, _, _ = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    clock = AuthorityClock()
    ctx = replace(authentication_context(kora_capture), clock=clock)
    token = await provider.issue(owner, "cli", ctx)

    clock.moment = EXPIRY - timedelta(microseconds=1)
    active = await provider.authenticate(bearer(token), ctx)
    clock.moment = EXPIRY
    with pytest.raises(KoraProtocolError) as expired:
        await provider.authenticate(bearer(token), ctx)
    await database.close()
    with pytest.raises(KoraProtocolError) as unavailable:
        await provider.authenticate(bearer(token), ctx)

    assert active.owner == owner
    assert_rejected(expired.value)
    assert unavailable.value.code == "authentication_unavailable"
    assert unavailable.value.retryable
    assert unavailable.value.__context__ is None
    assert unavailable.value.__cause__ is None
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["authenticate", "list", "revoke", "issue"])
async def test_cancellation_releases_pending_database_work(
    database: Database, directory: TeamDirectory, kora_capture: Capture, operation: str
) -> None:
    owner, _, _ = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    ledger = ConnectionLedger(database)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock())
    token = await provider.issue(owner, "cli", ctx)
    writer = operation in ("issue", "revoke")
    capacity = database.settings.pool_size + database.settings.max_overflow
    if database.dialect is Dialect.SQLITE:
        capacity = 1 if writer else SQLITE_READERS
    entered = asyncio.Event()

    async def attempt() -> object:
        entered.set()
        if operation == "list":
            return await provider.list_own(owner, None, ctx)
        if operation == "issue":
            return await provider.issue(owner, "mcp", ctx)
        if operation == "revoke":
            return await provider.revoke(token.token_id, ctx)
        return await provider.authenticate(bearer(token), ctx)

    async with AsyncExitStack() as held:
        for _ in range(capacity):
            await held.enter_async_context(
                database.transaction() if writer else database.read_transaction()
            )
        task = asyncio.create_task(attempt())
        try:
            await entered.wait()
            await turn()
            assert not task.done()
            assert ledger.outstanding == capacity

            task.cancel()
            await held.aclose()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    principal = await provider.authenticate(bearer(token), ctx)
    async with database.read_transaction() as reader:
        tokens = (await reader.execute(select(directory.token.c.id))).scalars().all()

    assert ledger.outstanding == 0
    assert principal.owner == owner
    assert tokens == [token.token_id]


@pytest.mark.asyncio
async def test_console_digest_rechecks_authority_and_token_revocation(
    database: Database, directory: TeamDirectory, kora_capture: Capture
) -> None:
    owner, one, _ = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock())
    token = await provider.issue(owner, "cli", ctx)
    digest = sha256(token.value.encode("ascii")).hexdigest()

    original = await provider.authenticate_digest(digest, ctx)
    async with database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == owner)
            .values(transcripts=False)
        )
    reduced = await provider.authenticate_digest(digest, ctx)
    await provider.revoke(token.token_id, ctx)
    with pytest.raises(KoraProtocolError) as rejection:
        await provider.authenticate_digest(digest, ctx)

    assert original.owner == reduced.owner == owner
    assert authorized_namespace_ids(original, NamespaceOperation.RESULT) == (one,)
    assert not authorized_namespace_ids(reduced, NamespaceOperation.RESULT)
    assert_rejected(rejection.value)


@pytest.mark.asyncio
async def test_membership_capacity_blocks_new_sign_in_and_token_issuance(
    database: Database, directory: TeamDirectory, kora_capture: Capture
) -> None:
    owner, _, two = await seed_owner(database, directory)
    provider = TeamCredentials(database, directory)
    ctx = replace(authentication_context(kora_capture), clock=AuthorityClock())

    async def extend(count: int) -> None:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            stamps = seed.stamps()
            grant = {
                "owner_id": owner,
                "viewer": True,
                "operator": False,
                "admin": False,
                "editor": False,
                "transcripts": False,
                "approve": False,
                **stamps,
            }
            for first in range(0, count, 500):
                ids = [seed.new_id() for _ in range(min(500, count - first))]
                await writer.execute(
                    insert(namespace),
                    [
                        {
                            "id": key,
                            "name": "n" + key.lower(),
                            "policy_revision": 1,
                            "policy": {},
                            **stamps,
                        }
                        for key in ids
                    ],
                )
                await writer.execute(
                    insert(directory.membership),
                    [{"namespace_id": key, **grant} for key in ids],
                )

    await extend(MAX_MEMBERSHIPS - 2)
    resolved = await provider.browser_owner(PERSON, ctx)
    token = await provider.issue(owner, "cli", ctx)
    principal = await provider.authenticate(bearer(token), ctx)
    async with database.transaction() as writer:
        admitted = await directory.permits_mutation(
            writer, owner, token.token_id, two, "operator", ctx.clock.now, lock=True
        )
    await extend(1)

    async with database.transaction() as writer:
        refused = await directory.permits_mutation(
            writer, owner, token.token_id, two, "operator", ctx.clock.now, lock=True
        )
    async with database.read_transaction() as reader:
        replay = await directory.permits_mutation(
            reader, owner, token.token_id, two, "operator", ctx.clock.now, lock=False
        )
    with pytest.raises(KoraProtocolError) as browser:
        await provider.browser_owner(PERSON, ctx)
    with pytest.raises(KoraProtocolError) as issuance:
        await provider.issue(owner, "mcp", ctx)
    with pytest.raises(KoraProtocolError) as listing:
        await provider.list_own(owner, None, ctx)
    with pytest.raises(KoraProtocolError) as existing:
        await provider.authenticate(bearer(token), ctx)
    async with database.read_transaction() as reader:
        tokens = (await reader.execute(select(directory.token.c.id))).scalars().all()

    assert admitted
    assert not refused
    assert not replay
    assert resolved == owner
    assert len(principal.team_grants) == MAX_MEMBERSHIPS
    assert_rejected(browser.value)
    assert_rejected(issuance.value)
    assert_rejected(listing.value)
    assert existing.value.code == "authentication_failed"
    assert tokens == [token.token_id]
