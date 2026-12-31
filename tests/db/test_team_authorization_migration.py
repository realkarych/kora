import asyncio
import base64
import hashlib
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import Connection, event, func, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.util import await_

from kora.db.bootstrap import BootstrapOutcome, initialize
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, DatabaseSettings, SqliteOrdinaryUpgradeRefused
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.run_event_page_v1 import RUN_EVENT_REVISION
from kora.db.tables import (
    graph_account_revision,
    metadata,
    namespace,
    run_account,
    team_identity,
    team_membership,
    team_token,
)
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.team_authorization_v1 import TABLES
from kora.db.types import JsonObject
from kora.protocols.time import SystemClock
from kora.standalone._startup import StartupRefused, prepare_database, prepare_directory
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.db.test_ordinary_sqlite_upgrade import (
    expect_upgrade,
    prepare_revision,
    retain_upgrade_wal,
    sqlite_files,
)
from tests.support.database_cases import database_cases
from tests.support.databases import encoded_sqlite_settings, sqlite_settings

PERMISSIONS: JsonObject = {"version": 1, "tools": [], "secrets": []}
HISTORY = (
    "SELECT * FROM api_token ORDER BY id",
    "SELECT * FROM bootstrap_initialization ORDER BY 1",
    "SELECT * FROM namespace ORDER BY id",
    "SELECT * FROM graph ORDER BY id",
    "SELECT * FROM graph_version ORDER BY id",
    "SELECT * FROM run ORDER BY id",
    "SELECT * FROM event ORDER BY id",
)


async def retained(connection: AsyncConnection) -> tuple[tuple[object, ...], ...]:
    rows: list[tuple[object, ...]] = []
    for query in HISTORY:
        result = await connection.exec_driver_sql(query)
        rows.extend((query, *row) for row in result)
    return tuple(rows)


async def populated(settings: DatabaseSettings) -> tuple[tuple[object, ...], ...]:
    await prepare_revision(settings, FIRST_CLAIM_CATALOG_REVISION)
    database = Database(settings)
    try:
        assert not await database_is_at_head(database)
        issued = await initialize(database, SystemClock().now)
        assert issued.outcome is BootstrapOutcome.INITIALIZED
        async with database.transaction() as writer:
            assert not await team_authorization_available(writer)
            ns = (await writer.execute(select(namespace.c.id))).scalar_one()
            seed = Seeder(writer)
            graph = await seed.graph(ns, "weekly_report")
            version = await seed.graph_version(graph, ir={"preserved": "Révision"})
            run = await seed.run(ns, graph, version)
            await seed.events(ns, run, 2)
            return await retained(writer)
    finally:
        await database.close()


async def assert_upgraded(
    settings: DatabaseSettings, before: tuple[tuple[object, ...], ...]
) -> None:
    database = Database(settings)
    try:
        assert await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            assert await team_authorization_available(reader)
            assert await retained(reader) == before
            for name, _ in TABLES:
                table = metadata.tables[name]
                assert await reader.scalar(select(func.count()).select_from(table)) == 0
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_team_upgrade_preserves_history_and_never_invents_accounts(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    before = await populated(settings)

    report = await upgrade_database(settings)
    repeat = await upgrade_database(settings)

    assert (report.from_revision, report.to_revision, report.steps) == (
        FIRST_CLAIM_CATALOG_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        14,
    )
    assert repeat.steps == 0
    await assert_upgraded(settings, before)


@pytest.mark.asyncio
async def test_interrupted_team_upgrade_rolls_back_and_resumes(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    before = await populated(settings)
    migrating = Database(settings)
    ledger = ConnectionLedger(migrating)
    entered = asyncio.Event()
    release = asyncio.Event()

    def interrupt(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith("CREATE TABLE graph_account_revision"):
            entered.set()
            await_(release.wait())

    event.listen(migrating.writer_engine.sync_engine, "after_cursor_execute", interrupt)

    task = asyncio.create_task(upgrade_database(settings, lambda _: migrating))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        event.remove(
            migrating.writer_engine.sync_engine, "after_cursor_execute", interrupt
        )
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            available = await team_authorization_available(reader)
            restored = await retained(reader)
        locks = await migration_lock_count(reopened)
    finally:
        await reopened.close()
    resumed = await upgrade_database(settings)

    assert ledger.opened == ledger.closed
    assert ledger.outstanding == migrating.units_in_flight() == locks == 0
    assert revision == FIRST_CLAIM_CATALOG_REVISION
    assert not available
    assert restored == before
    assert resumed.steps == 14
    await assert_upgraded(settings, before)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_personal_state_requires_explicit_upgrade_in_place(
    tmp_path: Path, encoding: str
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(tmp_path)
    assert not exists
    path = settings.sqlite_path
    path.touch(mode=0o600)
    encoded_sqlite_settings(path, encoding)
    await populated(settings)
    await retain_upgrade_wal(
        settings, FIRST_CLAIM_CATALOG_REVISION, FIRST_CLAIM_CATALOG_REVISION
    )
    snapshot = sqlite_files(path)
    paths = (path, path.parent, path.parent / "artifacts", path.parent / "workspaces")
    identities = [item.stat().st_ino for item in paths]

    with pytest.raises(StartupRefused):
        await prepare_database(settings, True, clock)
    refused = sqlite_files(path)
    await expect_upgrade(settings, FIRST_CLAIM_CATALOG_REVISION, 14)
    updated = sqlite_files(path)
    await expect_upgrade(settings, PERSONAL_PUBLICATION_REVISION, 0)
    unchanged = sqlite_files(path)
    same, present = prepare_directory(tmp_path)
    result = await prepare_database(same, present, clock)

    assert snapshot == refused
    assert updated == unchanged
    assert present
    assert same.sqlite_path == path
    assert [item.stat().st_ino for item in paths] == identities
    assert result.outcome is BootstrapOutcome.ALREADY_INITIALIZED
    assert result.cli_credential is result.mcp_credential is None


@pytest.mark.asyncio
async def test_team_upgrade_refuses_unleased_sqlite(tmp_path: Path) -> None:
    settings = sqlite_settings(tmp_path / "metadata.db")
    before = await populated(settings)
    database = Database(settings)
    try:
        with pytest.raises(SqliteOrdinaryUpgradeRefused):
            async with database.migration_connection() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(alembic_config(sync), "head")
                )

        async with database.read_snapshot() as reader:
            assert not await team_authorization_available(reader)
            assert await retained(reader) == before
    finally:
        await database.close()


async def check_identities(database: Database) -> None:
    sample = base64.urlsafe_b64encode(
        hashlib.shake_256(b"issuer").digest(1728)
    ).decode()
    prefix = "https://test.invalid/"
    issuer = prefix + sample[: 2048 - len(prefix)]
    subject = "A" + sample[2050:2304]
    async with database.transaction() as writer:
        seed = Seeder(writer)

        def identity(url: str, sub: str) -> dict[str, object]:
            return dict(
                id=seed.new_id(), issuer=url, subject=sub, enabled=True, **seed.stamps()
            )

        accepted = (
            (issuer, subject),
            (issuer.replace("test", "Test"), subject),
            (issuer, "a" + subject[1:]),
        )
        refused = (
            (issuer, subject),
            (issuer + "a", subject),
            (issuer, subject + "a"),
            (issuer[:-1] + "é", subject),
            (issuer, "é"),
            (issuer, ""),
            ("", subject),
        )

        for url, sub in accepted:
            await writer.execute(insert(team_identity).values(identity(url, sub)))
        for url, sub in refused:
            with pytest.raises(DBAPIError):
                async with writer.begin_nested():
                    await writer.execute(
                        insert(team_identity).values(identity(url, sub))
                    )
        rows = (
            await writer.execute(
                select(team_identity.c.issuer, team_identity.c.subject)
            )
        ).all()

    assert {(url, sub) for url, sub in rows} == set(accepted)


@pytest.mark.asyncio
async def test_team_identity_index_accepts_exact_byte_limits(
    database: Database,
) -> None:
    await check_identities(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be"])
async def test_team_identity_index_uses_ascii_lengths(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "identity.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    try:
        await check_identities(database)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_team_grants_tokens_and_revision_bindings_survive_refused_downgrade(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        owner = seed.new_id()
        graph = await seed.graph(ns)
        version = await seed.graph_version(graph)
        run = await seed.run(ns, graph, version)
        await writer.execute(
            insert(team_identity).values(
                id=owner,
                issuer="https://test.invalid",
                subject="A",
                enabled=True,
                **seed.stamps(),
            )
        )
        grants = insert(team_membership).values(
            owner_id=owner,
            namespace_id=ns,
            viewer=True,
            operator=False,
            editor=False,
            admin=False,
            transcripts=True,
            approve=False,
            **seed.stamps(),
        )
        token = insert(team_token).values(
            id=seed.new_id(),
            owner_id=owner,
            purpose="mcp",
            digest="f" * 64,
            expires_at=seed.clock.now() + timedelta(days=1),
            revoked_at=None,
            **seed.stamps(),
        )
        account = insert(graph_account_revision).values(
            graph_id=graph,
            revision=1,
            enabled=True,
            permissions=PERMISSIONS,
            **seed.stamps(),
        )
        binding = insert(run_account).values(
            run_id=run, graph_id=graph, revision=1, **seed.stamps()
        )
        for statement in (grants, token, account):
            await writer.execute(statement)
        await writer.execute(
            token.values(id=seed.new_id(), digest="c" * 64, purpose="cli")
        )
        another = token.values(id=seed.new_id(), digest="d" * 64)
        for invalid in (
            grants,
            grants.values(owner_id=seed.new_id()),
            token.values(id=seed.new_id()),
            another.values(purpose="web"),
            another.values(digest="q" * 64),
            another.values(expires_at=None),
            account,
            account.values(revision=0),
            binding.values(revision=2),
        ):
            with pytest.raises(DBAPIError):
                async with writer.begin_nested():
                    await writer.execute(invalid)
        await writer.execute(binding)
        await writer.execute(account.values(revision=2, enabled=False))

    with pytest.raises(
        RuntimeError,
        match="^restore a compatible backup to downgrade personal publication$",
    ):
        async with database.migration_connection() as migrator:
            await migrator.run_sync(
                lambda sync: command.downgrade(
                    alembic_config(sync), FIRST_CLAIM_CATALOG_REVISION
                )
            )

    async with database.read_snapshot() as reader:
        assert await team_authorization_available(reader)
        assert (
            await reader.execute(
                select(
                    team_membership.c.viewer,
                    team_membership.c.operator,
                    team_membership.c.transcripts,
                )
            )
        ).one() == (True, False, True)
        assert set(await reader.scalars(select(team_token.c.purpose))) == {"cli", "mcp"}
        assert (
            await reader.execute(
                select(
                    run_account.c.run_id, run_account.c.graph_id, run_account.c.revision
                )
            )
        ).one() == (run, graph, 1)
        assert (
            await reader.execute(
                select(
                    graph_account_revision.c.enabled,
                    graph_account_revision.c.permissions,
                ).order_by(graph_account_revision.c.revision)
            )
        ).all() == [(True, PERMISSIONS), (False, PERMISSIONS)]


async def reparse_token_purpose(database: Database, change: str) -> None:
    definition = text(
        "SELECT pg_catalog.pg_get_constraintdef(oid, true) "
        "FROM pg_catalog.pg_constraint WHERE conrelid = 'team_token'::regclass "
        "AND conname = 'ck_team_token_purpose'"
    )
    async with database.migration_connection() as writer:
        original: object = (await writer.execute(definition)).scalar_one()
        assert isinstance(original, str)
        assert original == (
            "CHECK (purpose::text = ANY (ARRAY['cli'::character varying, "
            "'mcp'::character varying]::text[]))"
        )
        replacement = {
            "reparsed": original,
            "wrong-purpose": original.replace("'mcp'", "'mcq'"),
            "weakened": "CHECK (purpose IN ('cli', 'mcp', 'web'))",
            "text-only": "CHECK (purpose::text = ANY (ARRAY['cli', 'mcp']::text[]))",
            "unvalidated": original + " NOT VALID",
        }[change]

        await writer.exec_driver_sql(
            "ALTER TABLE team_token DROP CONSTRAINT ck_team_token_purpose, "
            f"ADD CONSTRAINT ck_team_token_purpose {replacement}"
        )
        current: object = (await writer.execute(definition)).scalar_one()
        await writer.commit()

        if change == "reparsed":
            assert current == (
                "CHECK (purpose::text = ANY (ARRAY['cli'::character varying::text, "
                "'mcp'::character varying::text]))"
            )
        else:
            assert current != original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_kind", "change"),
    database_cases(
        sqlite=("installed",),
        postgresql=(
            "installed",
            "reparsed",
            "wrong-purpose",
            "weakened",
            "text-only",
            "unvalidated",
        ),
    ),
)
async def test_team_token_purpose_catalog(database: Database, change: str) -> None:
    expected = change in ("installed", "reparsed")
    if change != "installed":
        await reparse_token_purpose(database, change)

    ready = await database_is_at_head(database)

    assert ready is expected
    async with database.read_snapshot() as reader:
        if expected:
            assert await team_authorization_available(reader)
        else:
            with pytest.raises(ClaimSourcesRejected):
                await team_authorization_available(reader)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["stamp", "table", "index", "unique", "shadow", "constraint"]
)
async def test_mixed_authorization_schema_never_means_legacy(
    database: Database, change: str
) -> None:
    async with database.transaction() as writer:
        assert await team_authorization_available(writer)

        if change == "stamp":
            await writer.execute(
                text("UPDATE alembic_version SET version_num = :old"),
                {"old": FIRST_CLAIM_CATALOG_REVISION},
            )
        elif change == "table":
            await writer.exec_driver_sql("DROP TABLE run_account")
        elif change in ("index", "unique"):
            await writer.exec_driver_sql("DROP INDEX ix_team_token_owner_id")
            if change == "unique":
                await writer.exec_driver_sql(
                    "CREATE UNIQUE INDEX ix_team_token_owner_id "
                    "ON team_token (owner_id)"
                )
        elif change == "shadow":
            await writer.exec_driver_sql("CREATE TEMP TABLE run_account (run_id TEXT)")
        else:
            await writer.exec_driver_sql(
                "ALTER TABLE run_account ADD COLUMN other INTEGER"
            )

        with pytest.raises(ClaimSourcesRejected):
            await team_authorization_available(writer)
    if change != "shadow":
        assert not await database_is_at_head(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revision", ["0032", "0033", RUN_EVENT_REVISION, FIRST_CLAIM_CATALOG_REVISION]
)
async def test_only_verified_predecessors_allow_unbound_claims(
    empty_database_settings: DatabaseSettings, revision: str
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, revision)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            assert not await team_authorization_available(writer)

            if revision == "0032":
                await writer.exec_driver_sql(
                    "CREATE TABLE attempt_first_claim_basis (id INTEGER)"
                )
            elif (
                revision == FIRST_CLAIM_CATALOG_REVISION
                and writer.dialect.name == "sqlite"
            ):
                await writer.exec_driver_sql(
                    "DROP TABLE first_claim_verified_worker_launch"
                )
            else:
                await writer.exec_driver_sql("DROP TABLE attempt_first_claim_basis")

            with pytest.raises(ClaimSourcesRejected):
                await team_authorization_available(writer)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_team_upgrade_refuses_existing_table_without_adopting_data(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    before = await populated(settings)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            await writer.exec_driver_sql("CREATE TABLE run_account (marker INTEGER)")
            await writer.exec_driver_sql("INSERT INTO run_account VALUES (42)")
    finally:
        await database.close()

    with pytest.raises(DBAPIError):
        await upgrade_database(settings)
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            intact = await retained(reader)
            marker = await reader.scalar(text("SELECT marker FROM run_account"))
            with pytest.raises(ClaimSourcesRejected):
                await team_authorization_available(reader)

        assert revision == FIRST_CLAIM_CATALOG_REVISION
        assert intact == before
        assert marker == 42
        assert not await database_is_at_head(reopened)
    finally:
        await reopened.close()
