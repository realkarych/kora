import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError, OperationalError

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.first_claim_basis import first_claim_basis_available
from kora.db.first_claim_catalog_v1 import (
    FIRST_CLAIM_CATALOG_REVISION,
    INSTALLATION,
    PROVIDERS,
    RENDERER,
)
from kora.db.identifiers import encode
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.run_event_page_v1 import RUN_EVENT_REVISION
from kora.db.tables import metadata
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.support.databases import copy_sqlite_template, encoded_sqlite_settings


@pytest.mark.asyncio
async def test_first_claim_catalog_refuses_downgrade_without_changing_its_revision(
    empty_database_settings: DatabaseSettings,
) -> None:
    await prepare_revision(empty_database_settings, FIRST_CLAIM_CATALOG_REVISION)
    database = Database(empty_database_settings)
    try:
        with pytest.raises(RuntimeError, match="restore a compatible backup"):
            async with database.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), RUN_EVENT_REVISION
                    )
                )

        async with database.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            assert await first_claim_basis_available(reader)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_first_claim_catalog_rejects_extra_native_objects(
    database: Database,
) -> None:
    schema_damage = (
        f"CREATE INDEX extra_renderer_lookup ON {RENDERER} (descriptor)"
        if database.dialect is Dialect.SQLITE
        else f"CREATE TABLE {RENDERER} (descriptor bytea)"
    )
    async with database.read_snapshot() as reader:
        assert await first_claim_basis_available(reader)
    async with database.transaction() as writer:
        await writer.exec_driver_sql(schema_damage)

    reopened = Database(database.settings)
    try:
        for composition in (database, reopened):
            if database.dialect is Dialect.SQLITE:
                assert not await database_is_at_head(composition)
            async with composition.read_snapshot() as reader:
                with pytest.raises(ClaimSourcesRejected):
                    await first_claim_basis_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", ["0032", "0033", RUN_EVENT_REVISION])
async def test_first_claim_catalog_does_not_belong_to_predecessor(
    empty_database_settings: DatabaseSettings,
    revision: str,
) -> None:
    database = Database(empty_database_settings)
    try:
        async with database.migration_connection() as migrator:
            await migrator.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), revision)
            )
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                f"CREATE TABLE {RENDERER} (descriptor_sha256 TEXT PRIMARY KEY)"
            )
    finally:
        await database.close()

    reopened = Database(empty_database_settings)
    try:
        async with reopened.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == revision
            with pytest.raises(ClaimSourcesRejected):
                await first_claim_basis_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_first_claim_catalog_rejects_temp_shadow_on_own_checkout(
    sqlite_template: Path, tmp_path: Path
) -> None:
    database = Database(copy_sqlite_template(sqlite_template, tmp_path / "claim.db"))
    try:
        async with database.transaction() as writer:
            assert await first_claim_basis_available(writer)
            await writer.exec_driver_sql(
                f"CREATE TEMP TABLE {RENDERER} (descriptor_sha256 TEXT PRIMARY KEY)"
            )
            with pytest.raises(ClaimSourcesRejected):
                await first_claim_basis_available(writer)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_cold_writer_cannot_join_catalog_acquisition_at_replaced_main(
    sqlite_template: Path, tmp_path: Path
) -> None:
    original = copy_sqlite_template(sqlite_template, tmp_path / "claim.db")
    successor = copy_sqlite_template(sqlite_template, tmp_path / "replacement.db")
    with closing(sqlite3.connect(successor.sqlite_path)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == (
            "delete",
        )
    replacement = successor.sqlite_path.read_bytes()
    acquired = Database(original)
    try:
        async with acquired.read_snapshot() as reader:
            assert await first_claim_basis_available(reader)
        await acquired.reader_engine.dispose()
        successor.sqlite_path.replace(original.sqlite_path)
        with pytest.raises(OperationalError, match="unable to open"):
            async with acquired.transaction():
                pytest.fail("a replacement main entered the old writer")
        with pytest.raises(OperationalError, match="unable to open"):
            async with acquired.read_snapshot():
                pytest.fail("a replacement main entered the old reader")
        assert original.sqlite_path.read_bytes() == replacement
        assert list(tmp_path.iterdir()) == [original.sqlite_path.resolve()]
    finally:
        await acquired.close()

    restarted = Database(original)
    try:
        async with restarted.read_snapshot() as reader:
            assert await first_claim_basis_available(reader)
        async with restarted.transaction() as writer:
            assert await first_claim_basis_available(writer)
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_sqlite_catalog_enforces_binary_widths_and_immediate_domain_references(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "claim.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    providers = metadata.tables[PROVIDERS]
    renderer = metadata.tables[RENDERER]
    installation = metadata.tables[INSTALLATION]
    digest = bytes(range(32))
    domain, runtime, vcs, other_domain = (encode(value) for value in range(1, 5))
    provider: dict[str, object] = {
        "role": "runtime",
        "selection_id": runtime,
        "selection_revision": 1,
        "execution_domain_id": domain,
        "provider_name": "local",
        "implementation_version": " " + "~" * 63,
        "descriptor": b"v" * 16_384,
        "descriptor_sha256": digest,
    }
    active: dict[str, object] = {
        "execution_domain_id": domain,
        "generation": 1,
        "host_id": b"host",
        "state_root_device": bytes(8),
        "state_root_inode": bytes([255]) * 8,
        "state_root_owner_uid": 2**32 - 1,
        "runtime_role": "runtime",
        "runtime_selection_id": runtime,
        "runtime_selection_revision": 1,
        "vcs_role": "vcs",
        "vcs_selection_id": vcs,
        "vcs_selection_revision": 1,
        "renderer_behavior_sha256": digest,
    }

    try:
        async with database.transaction() as writer:
            await writer.execute(insert(providers).values(provider))
            await writer.execute(
                insert(providers).values(
                    provider | {"role": "vcs", "selection_id": vcs}
                )
            )
            await writer.execute(
                insert(renderer).values(descriptor_sha256=digest, descriptor=b"v")
            )
        for values in (
            {"provider_name": "Upper"},
            {"selection_id": runtime + "\x00"},
            {"implementation_version": "é"},
            {"descriptor": b"v" * 16_385},
            {"descriptor_sha256": bytes(31)},
            {"selection_revision": 0},
        ):
            with pytest.raises(IntegrityError, match="CHECK constraint failed"):
                async with database.transaction() as writer:
                    await writer.execute(
                        insert(providers).values(
                            provider | {"selection_revision": 2} | values
                        )
                    )
        for values, reason in (
            ({"execution_domain_id": other_domain}, "FOREIGN KEY"),
            ({"renderer_behavior_sha256": bytes(32)}, "FOREIGN KEY"),
            ({"harness_role": "harness"}, "CHECK"),
            ({"state_root_device": bytes(7)}, "CHECK"),
            ({"state_root_owner_uid": 2**32}, "CHECK"),
        ):
            with pytest.raises(IntegrityError, match=f"{reason} constraint failed"):
                async with database.transaction() as writer:
                    await writer.execute(insert(installation).values(active | values))
        async with database.transaction() as writer:
            await writer.execute(insert(installation).values(active))
        async with database.read_snapshot() as reader:
            assert await first_claim_basis_available(reader)
            row = (await reader.execute(select(installation))).mappings().one()
            assert row == active | {
                "harness_role": None,
                "harness_selection_id": None,
                "harness_selection_revision": None,
            }
    finally:
        await database.close()
