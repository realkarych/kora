import pytest

from kora.db.connection import Database, DatabaseSettings
from kora.db.migrations import current_revision, upgrade_database
from kora.db.migrations.environment import alembic_config, head_revision, pending_steps
from tests.db.test_migrations import HEAD_REVISION
from tests.measurements.harness import new_report
from tests.measurements.pricing_lifetime_support import (
    PRICING_MIGRATION_STEPS,
    pricing_close_recovery,
    pricing_interruption,
)


def test_pricing_migration_count_matches_the_path_from_0001_to_head() -> None:
    config = alembic_config()

    steps = pending_steps(config, "0001", head_revision(config))

    assert steps == PRICING_MIGRATION_STEPS


@pytest.mark.asyncio
async def test_pricing_interruption_cancels_both_upgrades(
    empty_database_settings: DatabaseSettings,
) -> None:
    report = new_report()
    workload = f"{empty_database_settings.dialect.value}_pricing_contended_cancel"

    await pricing_interruption(empty_database_settings, report)

    assert [
        sample.count for sample in report.samples if sample.workload == workload
    ] == [2]


@pytest.mark.asyncio
async def test_pricing_measurement_recovers_to_current_schema(
    empty_database_settings: DatabaseSettings,
) -> None:
    report = new_report()

    await pricing_close_recovery(empty_database_settings, report)

    database = Database(empty_database_settings)
    try:
        async with database.read_transaction() as connection:
            revision = await connection.run_sync(current_revision)
    finally:
        await database.close()
    rerun = await upgrade_database(empty_database_settings)
    assert revision == HEAD_REVISION
    assert (rerun.from_revision, rerun.to_revision, rerun.steps) == (
        HEAD_REVISION,
        HEAD_REVISION,
        0,
    )
