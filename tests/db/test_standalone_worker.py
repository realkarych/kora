import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, insert, select, update

from kora.conformance.authentication import authentication_context, kora_capture
from kora.conformance.capture import WAIT_SECONDS, Capture
from kora.db.bootstrap import default_credential, digest_of, initialize
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.standalone_worker import (
    WorkerAuthority,
    WorkerCredentialRefused,
    issue_worker_credential,
    replace_worker_digest,
)
from kora.db.tables import api_token, bootstrap_initialization, worker
from kora.db.token_statements import REVOKED
from kora.db.tokens import revoke_token
from kora.observability.catalog import RESERVED_KEYS
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import RequestInfo
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import SystemClock
from kora.standalone._worker_credential import (
    COMPONENT,
    WorkerCredential,
    activate,
    settle,
)
from tests.db.test_bootstrap import MOMENT, clock, snapshot
from tests.support.event_loop import turn

__all__ = ["kora_capture"]


async def issue(
    database: Database, token: str, now: datetime = MOMENT
) -> WorkerAuthority:
    async with database.transaction() as connection:
        issuance = await issue_worker_credential(
            connection, digest_of(token), lambda: now
        )
    return issuance.authority


async def prepare(database: Database) -> WorkerAuthority:
    await initialize(database, clock)
    return await issue(database, default_credential())


async def credential(
    database: Database, capture: Capture, resources: AsyncExitStack
) -> WorkerCredential:
    log = capture.diagnostics.logger(COMPONENT)
    return await settle(
        activate(database, SystemClock(), resources, capture.diagnostics, log)
    )


@pytest.mark.asyncio
async def test_worker_credential_preserves_rights_and_refuses_stale_release(
    database: Database, kora_capture: Capture
) -> None:
    personal = await initialize(database, clock)
    old = default_credential()
    authority = await issue(database, old)
    auth = StaticTokenAuthenticator({}, database)
    context = authentication_context(kora_capture)
    request = RequestInfo("Bearer " + old)
    original = await auth.authenticate(request, context)

    async with AsyncExitStack() as resources:
        current = await credential(database, kora_capture, resources)
        fresh = RequestInfo("Bearer " + current.token)
        with pytest.raises(KoraProtocolError, match="Authentication is required"):
            await auth.authenticate(request, context)
        with pytest.raises(WorkerCredentialRefused):
            async with database.transaction() as connection:
                await replace_worker_digest(
                    connection,
                    authority,
                    digest_of(old),
                    digest_of(default_credential()),
                    MOMENT,
                )
        accepted = await auth.authenticate(fresh, context)
        active = await snapshot(database)
    with pytest.raises(KoraProtocolError, match="Authentication is required"):
        await auth.authenticate(fresh, context)
    records = kora_capture.finish()

    assert current.principal == original == accepted
    assert original.token_id == authority.token_id
    assert original.owner == authority.worker_id
    assert original.kind == "service"
    assert original.runtime == "local"
    assert not original.approve
    assert not original.platform
    [grant] = original.namespaces
    assert grant.namespace_id == authority.namespace_id
    assert not grant.transcripts
    for secret in (
        personal.cli_credential,
        personal.mcp_credential,
        old,
        current.token,
    ):
        assert secret is not None
        if secret in repr((current, records, active)):
            raise AssertionError("credential disclosure")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "bootstrap_owner",
        "owner",
        "runtime",
        "personal",
        "approval",
        "platform",
        "namespace",
        "transcripts",
        "expired",
        "boundary",
        "revoked",
    ],
)
async def test_worker_credential_refuses_incompatible_authority(
    database: Database, case: str
) -> None:
    authority = await prepare(database)
    changes: dict[str, dict[str, object]] = {
        "owner": {"owner": "other"},
        "runtime": {"runtime": "other"},
        "personal": {"kind": "user", "runtime": None},
        "approval": {"approve": True},
        "platform": {"platform": True},
        "namespace": {"namespaces": []},
        "transcripts": {
            "namespaces": [
                {"namespace_id": authority.namespace_id, "transcripts": True}
            ]
        },
        "expired": {"expires_at": MOMENT - timedelta(microseconds=1)},
        "boundary": {"expires_at": MOMENT},
        "revoked": {"expires_at": REVOKED},
    }
    when = datetime(1969, 1, 1, tzinfo=UTC) if case == "revoked" else MOMENT
    async with database.transaction() as connection:
        if case == "missing":
            await connection.execute(delete(bootstrap_initialization))
        elif case == "bootstrap_owner":
            await connection.execute(
                update(bootstrap_initialization).values(
                    owner=IdentifierGenerator(clock).new()
                )
            )
        else:
            await connection.execute(
                update(api_token)
                .where(api_token.c.id == authority.token_id)
                .values(**changes[case])
            )
    before = await snapshot(database)

    with pytest.raises(WorkerCredentialRefused):
        await issue(database, default_credential(), when)
    after = await snapshot(database)

    assert before == after
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_worker_credential_preserves_expiry_and_concurrent_revocation(
    database: Database, kora_capture: Capture
) -> None:
    authority = await prepare(database)
    expires = SystemClock().now() + timedelta(days=1)
    async with database.transaction() as connection:
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == authority.token_id)
            .values(expires_at=expires)
        )

    async with AsyncExitStack() as resources:
        current = await credential(database, kora_capture, resources)
        active = await snapshot(database)
        async with database.transaction() as connection:
            await revoke_token(connection, current.principal.token_id)
    with pytest.raises(WorkerCredentialRefused):
        await issue(database, default_credential())
    final = await snapshot(database)

    assert [row["expires_at"] for row in active[1] if row["kind"] == "service"] == [
        expires
    ]
    assert [row["expires_at"] for row in final[1] if row["kind"] == "service"] == [
        REVOKED
    ]


async def fill_registry(
    database: Database, authority: WorkerAuthority, size: int, conflict: str
) -> None:
    generator = IdentifierGenerator(clock)
    services: list[dict[str, object]] = []
    workers: list[dict[str, object]] = []
    for index in range(size):
        last = index == size - 1
        local_id = generator.new()
        token_id = generator.new()
        services.append(
            {
                "id": token_id,
                "kind": "service",
                "owner": authority.worker_id
                if last and conflict == "token"
                else local_id,
                "runtime": "local",
                "digest": digest_of(default_credential()),
                "approve": False,
                "platform": False,
                "namespaces": [
                    {"namespace_id": authority.namespace_id, "transcripts": False}
                ],
                "created_at": MOMENT,
                "updated_at": MOMENT,
            }
        )
        if last and conflict == "token":
            continue
        workers.append(
            {
                "id": authority.worker_id
                if last and conflict == "registered"
                else local_id,
                "token_id": authority.token_id
                if last and conflict == "worker"
                else token_id,
                "incarnation_id": generator.new(),
                "execution_domain_id": generator.new(),
                "runtime": "local",
                "version": "0.1.0",
                "capacity": 1,
                "last_seen_at": MOMENT,
                "created_at": MOMENT,
                "updated_at": MOMENT,
            }
        )
    async with database.transaction() as connection:
        await connection.execute(insert(api_token), services)
        if workers:
            await connection.execute(insert(worker), workers)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 512])
@pytest.mark.parametrize("conflict", ["none", "token", "worker", "registered"])
async def test_worker_credential_checks_reverse_ownership(
    database: Database, size: int, conflict: str
) -> None:
    authority = await prepare(database)
    await fill_registry(database, authority, size, conflict)
    original = await snapshot(database)

    if conflict == "none":
        renewed = await issue(database, default_credential())
        assert renewed == authority
    else:
        with pytest.raises(WorkerCredentialRefused):
            await issue(database, default_credential())
    final = await snapshot(database)

    assert (original == final) == (conflict != "none")
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_worker_credential_reports_unconfirmed_retirement(
    database: Database, kora_capture: Capture
) -> None:
    authority = await prepare(database)
    replacement = default_credential()
    async with AsyncExitStack() as resources:
        await credential(database, kora_capture, resources)
        await issue(database, replacement)

        with pytest.raises(WorkerCredentialRefused):
            await resources.aclose()
    auth = StaticTokenAuthenticator({}, database)
    actual = await auth.authenticate(
        RequestInfo("Bearer " + replacement), authentication_context(kora_capture)
    )
    records = kora_capture.finish()

    assert actual.token_id == authority.token_id
    transitions = [row for row in records if row["component"] == COMPONENT]
    assert [(row["event"], row["level"]) for row in transitions] == [
        ("standalone.worker_credential", "INFO"),
        ("standalone.worker_credential_failed", "ERROR"),
    ]
    assert transitions[-1].keys() == RESERVED_KEYS
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_worker_credential_settles_before_release(
    database: Database, kora_capture: Capture
) -> None:
    authority = await prepare(database)
    before = await snapshot(database)
    entered = asyncio.Event()

    async def launch() -> None:
        async with AsyncExitStack() as resources:
            await credential(database, kora_capture, resources)
            entered.set()

    async with asyncio.timeout(WAIT_SECONDS):
        async with database.transaction() as writer:
            await writer.execute(select(bootstrap_initialization).with_for_update())
            pending = asyncio.create_task(launch())
            while database.units_in_flight() < 2:
                await turn()
            pending.cancel()
            await turn()
            pending.cancel()
            await turn()
            retained = not pending.done()
        with pytest.raises(asyncio.CancelledError):
            await pending
    final = await snapshot(database)
    records = kora_capture.finish()

    assert retained
    assert not entered.is_set()
    assert database.units_in_flight() == 0
    assert before != final
    assert [row["id"] for row in final[1] if row["kind"] == "service"] == [
        authority.token_id
    ]
    assert [
        row["outcome"]
        for row in records
        if row["event"] == "standalone.worker_credential"
    ] == ["rotated", "retired"]
