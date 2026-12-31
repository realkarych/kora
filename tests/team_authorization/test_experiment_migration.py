from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.evaluation_plan import checked_plan
from kora.api.evaluation_report import compare
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db import evaluations, tables
from kora.db.connection import (
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.experiments_v1 import EXPERIMENTS_REVISION
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.protection_v1 import PROTECTION_REVISION
from kora.db.team_authentication import TeamDirectory
from kora.db.team_authorization_schema import experiments_available
from kora.engine.graph_accounts import GraphAccounts
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import api_capture, open_pilot
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]

HISTORY = (
    tables.namespace,
    tables.team_identity,
    tables.api_token,
    tables.worker,
    tables.graph,
    tables.graph_version,
    tables.graph_default,
    tables.graph_account_revision,
    tables.graph_protection,
    tables.release_candidate,
    tables.run,
    tables.run_account,
    tables.run_inputs,
    tables.node_instance,
    tables.attempt,
    tables.attempt_dispatcher,
    tables.artifact_version,
    tables.usage_record,
    tables.event,
    tables.eval_suite,
    tables.eval_plan,
    tables.eval_job,
    tables.eval_action,
    tables.eval_observation,
)


async def snapshot(reader: AsyncConnection) -> dict[str, list[dict[str, object]]]:
    return {
        table.name: [
            dict(row)
            for row in (
                await reader.execute(select(table).order_by(*table.primary_key.columns))
            ).mappings()
        ]
        for table in HISTORY
    }


async def refuse(database: Database, target: str, message: str) -> None:
    with pytest.raises(RuntimeError, match=message):
        async with database.migration_connection() as writer:
            await writer.run_sync(
                lambda sync: command.downgrade(alembic_config(sync), target)
            )


@pytest.mark.asyncio
async def test_experiment_upgrade_preserves_paired_evidence_and_outstanding_job(
    empty_database_settings: DatabaseSettings,
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, EVALUATIONS_REVISION)
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        proposal, report = await short_evaluation(pilot)
        outstanding = await pilot.propose(key="outstanding")
        await pilot.start(outstanding)
        runner = case.service.evaluations
        assert runner
        await runner.step()
        async with case.service.database.read_snapshot() as reader:
            expected = await snapshot(reader)
        now = case.service.clock.now()
    graph = report.plan.graph_id
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            for table in HISTORY:
                if rows := expected[table.name]:
                    await writer.execute(insert(table), rows)

        await refuse(
            before,
            PROTECTION_REVISION,
            "^restore a compatible backup to downgrade team evaluations$",
        )
        if before.dialect is Dialect.SQLITE:
            with pytest.raises(SqliteOrdinaryUpgradeRefused):
                async with before.migration_connection() as writer:
                    await writer.run_sync(
                        lambda sync: command.upgrade(
                            alembic_config(sync), EXPERIMENTS_REVISION
                        )
                    )
        assert not await database_is_at_head(before)
        async with before.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == EVALUATIONS_REVISION
            assert not await reader.run_sync(experiments_available)
            assert await snapshot(reader) == expected
    finally:
        await before.close()

    upgrade = await upgrade_database(settings)
    after = Database(settings)
    try:
        await refuse(
            after,
            EVALUATIONS_REVISION,
            "^restore a compatible backup to downgrade personal publication$",
        )
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == PERSONAL_PUBLICATION_REVISION
            )
            assert await reader.run_sync(experiments_available)
            actual = await snapshot(reader)
            job, plan = await checked_plan(reader, graph, proposal.plan_id[3:])
            pairs, scores, blockers, digest = await compare(
                reader, runner.read, plan, job, now, active=False
            )
            active = await evaluations.Store(reader, graph).active_plan()
            (pending,) = await evaluations.slots(reader, outstanding.plan_id[3:])
            parent = await evaluations.parent(reader, plan.namespace_id, pending.run_id)
            for team in (True, False):
                assert not await GraphAccounts().permits_claim(
                    reader,
                    plan.namespace_id,
                    graph,
                    pending.run_id,
                    team=team,
                    lock=False,
                )
            for table in (
                tables.experiment,
                tables.experiment_ticket,
                tables.experiment_action,
            ):
                assert (await reader.execute(select(table))).first() is None
    finally:
        await after.close()

    assert (upgrade.from_revision, upgrade.to_revision, upgrade.steps) == (
        EVALUATIONS_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        7,
    )
    assert ready
    assert actual == expected
    assert plan == report.plan
    assert tuple(pairs) == report.pairs
    assert scores == report.scores
    assert blockers == []
    assert digest == report.report_digest
    assert active == outstanding.plan_id[3:]
    assert pending.evidence is None
    assert parent
    assert parent.graph_version_id == plan.baseline.version[3:]


@pytest.mark.asyncio
async def test_experiment_table_damage_refuses_database_admission(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        await writer.exec_driver_sql(
            "ALTER TABLE experiment_ticket ADD COLUMN unexpected INTEGER"
        )

    ready = await database_is_at_head(database)
    async with database.read_snapshot() as reader:
        available = await reader.run_sync(experiments_available)

    assert not ready
    assert not available
