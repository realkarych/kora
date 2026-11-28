from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from kora.db.connection import Database, parse_database_url
from kora.db.custody_schema import (
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.migrations.environment import MIGRATIONS_DIRECTORY
from kora.db.run_event_maintenance_admission import (
    POSITION_AUTHORITY,
    fresh_position_authority,
    position_migration_authority,
)
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.sqlite.driver import NativeRetirement
from tests.api.guarded_sqlite_marker_child import isolated_head
from tests.api.guarded_sqlite_prebind_child import (
    held_main_descriptors,
    native_identity,
)
from tests.api.isolated_sqlite_marker_witness import (
    assert_combined_upgrade_refuses_empty_catalog,
    combined_alembic_config,
)
from tests.db.closing import ConnectionLedger


def test_private_frontier_graph_does_not_change_installed_head() -> None:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    assert ScriptDirectory.from_config(config).get_current_head() == POSITION_REVISION
    assert isolated_head() == ISOLATED_FRONTIER_REVISION
    assert isolated_head(ISOLATED_PARTICIPANT_REVISION) == ISOLATED_PARTICIPANT_REVISION


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "with_ordinary_authority"),
    [
        (ISOLATED_FRONTIER_REVISION, False),
        (ISOLATED_FRONTIER_REVISION, True),
        (ISOLATED_PARTICIPANT_REVISION, False),
        (ISOLATED_PARTICIPANT_REVISION, True),
        ("head", True),
        ("heads", True),
    ],
)
async def test_combined_sqlite_targets_refuse_on_ordinary_checkout(
    tmp_path: Path, target: str, with_ordinary_authority: bool
) -> None:
    path = tmp_path.resolve() / "main.db"
    database = Database(parse_database_url(f"sqlite+aiosqlite:///{path}"))
    ledger = ConnectionLedger(database)
    sidecars = tuple(
        path.with_name(path.name + s) for s in ("-wal", "-shm", "-journal")
    )
    try:
        async with database.migration_connection() as checkout:
            main = native_identity(path)
            assert held_main_descriptors(main)
            resources = (main, *(native_identity(p) for p in sidecars if p.exists()))
            config = await checkout.run_sync(combined_alembic_config)
            assert set(ScriptDirectory.from_config(config).get_heads()) == {
                POSITION_REVISION,
                ISOLATED_PARTICIPANT_REVISION,
            }
            if with_ordinary_authority:
                checkout.info[POSITION_AUTHORITY] = await checkout.run_sync(
                    fresh_position_authority
                )
                assert await checkout.run_sync(position_migration_authority) is None
            try:
                await checkout.run_sync(
                    assert_combined_upgrade_refuses_empty_catalog, config, target
                )
            finally:
                checkout.info.pop(POSITION_AUTHORITY, None)
    finally:
        await database.close()
    assert ledger.opened == ledger.closed == 1
    assert ledger.outstanding == database.units_in_flight() == 0
    assert NativeRetirement.drain(path)
    assert all(not held_main_descriptors(resource) for resource in resources)
    assert all(not p.exists() for p in sidecars)
