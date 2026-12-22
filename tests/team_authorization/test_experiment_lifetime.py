import asyncio
from pathlib import Path

import pytest
from sqlalchemy import Connection, event
from sqlalchemy.util import await_

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import api_capture, open_pilot
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_worker_exits_between_paired_and_experiment_checks(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    engine = service.database.reader_engine.sync_engine
    triggered, checked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def block(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        task = asyncio.current_task()
        if task is tick and "FROM eval_job" in statement:
            triggered.set()
        elif task is claim and "FROM eval_observation" in statement:
            checked.set()
        else:
            return
        await_(release.wait())

    async def trigger() -> bool:
        assert service.scheduler
        assert service.scheduler.triggers
        return await service.scheduler.triggers()

    async def permits() -> bool:
        assert service.execution
        assert service.execution.recorded_claim
        async with service.database.read_snapshot() as reader:
            return await service.execution.recorded_claim(
                reader, service.identifiers.new()
            )

    try:
        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            try:
                async with open_pilot(case, directory, client, preparer, tmp_path):
                    tick = group.create_task(trigger())
                    claim = group.create_task(permits())
                    event.listen(engine, "after_cursor_execute", block)
                    await asyncio.gather(triggered.wait(), checked.wait())
            finally:
                release.set()
    finally:
        if event.contains(engine, "after_cursor_execute", block):
            event.remove(engine, "after_cursor_execute", block)

    assert service.execution is None
    assert not tick.result()
    assert not claim.result()
