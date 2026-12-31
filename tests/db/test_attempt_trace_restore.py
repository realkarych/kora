import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.first_claim_basis import claim_basis_revision, first_claim_basis_available
from kora.db.migrations import database_is_at_head
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.db.tables import attempt_trace
from kora.db.team_authorization_schema import (
    attempt_traces_available,
    personal_publication_available,
    state_rotation_available,
    team_authorization_available,
)
from tests.db.test_shared_migration import installed, locks
from tests.support.databases import (
    POSTGRES_USER,
    TEMPLATE_DATABASE,
    PostgresServer,
    copy_sqlite_template,
    valid_database_name,
)


def restore(server: PostgresServer, destination: str) -> None:
    container = server.container
    assert container is not None
    destination = valid_database_name(destination)
    created = container.exec(["mktemp"])
    assert created.exit_code == 0
    archive = created.output.decode("ascii").strip()
    try:
        dump = container.exec(
            ["pg_dump", "-U", POSTGRES_USER, "-Fc", "-f", archive, TEMPLATE_DATABASE]
        )
        assert dump.exit_code == 0
        restored = container.exec(
            [
                "pg_restore",
                "-U",
                POSTGRES_USER,
                "--exit-on-error",
                "-d",
                destination,
                archive,
            ]
        )
        assert restored.exit_code == 0
    finally:
        container.exec(["rm", "-f", archive])


@pytest.mark.asyncio
async def test_restored_head_accepts_shared_read_and_write_leases(
    empty_database_settings: DatabaseSettings,
    request: pytest.FixtureRequest,
    sqlite_template: Path,
) -> None:
    settings = empty_database_settings
    postgres = settings.dialect is Dialect.POSTGRESQL
    if postgres:
        server: PostgresServer = request.getfixturevalue("postgres_server")
        name = settings.url.database
        assert name is not None
        await asyncio.to_thread(restore, server, name)
    else:
        copy_sqlite_template(sqlite_template, settings.sqlite_path)
    database = installed(settings)
    observer = Database(settings)

    try:
        head = await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            tables = await reader.run_sync(attempt_traces_available)
            publications = await reader.run_sync(personal_publication_available)
            rotation = await reader.run_sync(state_rotation_available)
            revision = await claim_basis_revision(reader)
            team = await team_authorization_available(reader)
            read_locks = await locks(observer) if postgres else []
        async with database.transaction() as writer:
            basis = await first_claim_basis_available(writer)
            rows = (await writer.execute(select(attempt_trace))).all()
            write_locks = await locks(observer) if postgres else []
        released = await locks(observer) if postgres else []
    finally:
        await database.close()
        await observer.close()

    assert head
    assert tables
    assert publications
    assert rotation
    assert team
    assert basis
    assert revision == STATE_ROTATION_REVISION
    assert read_locks == write_locks == ([("ShareLock", True)] if postgres else [])
    assert rows == released == []
