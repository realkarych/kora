import asyncio
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.database_cases import SELECTED_DATABASES
from tests.support.databases import DatabaseKind
from tests.team_authorization.evaluation_stand import api_capture, open_pilot
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


if DatabaseKind.SQLITE in SELECTED_DATABASES:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("database_kind", [DatabaseKind.SQLITE])
    async def test_expired_turn_cancels_and_joins_stalled_scheduler(
        case: TeamCase,
        directory: TeamDirectory,
        client: OidcClient,
        preparer: DeploymentPreparer,
        tmp_path: Path,
    ) -> None:
        deadline = asyncio.timeout(None)
        blocked = asyncio.Future[bool]()
        running = asyncio.Future[asyncio.Task[object]]()
        expired = None
        scheduler = None
        owner = None

        async def stalled() -> bool:
            task = asyncio.current_task()
            assert task is not None
            running.set_result(task)
            deadline.reschedule(asyncio.get_running_loop().time())
            return await blocked

        async with asyncio.timeout(15):
            with pytest.RaisesGroup(TimeoutError) as failure:
                async with open_pilot(
                    case, directory, client, preparer, tmp_path
                ) as pilot:
                    owner = pilot.worker_owner
                    scheduler = case.service.scheduler
                    assert scheduler is not None
                    scheduler.triggers = stalled
                    async with pilot.scheduler_turns(run_triggers=True) as turns:
                        await turns.wait_until_idle()
                        try:
                            async with deadline:
                                await turns.advance()
                        except TimeoutError as error:
                            expired = error
                            raise

        assert expired is not None
        assert isinstance(expired.__cause__, asyncio.CancelledError)
        assert failure.value.exceptions == (expired,)
        assert scheduler is not None
        assert scheduler.triggers is stalled
        assert blocked.cancelled()
        assert running.result().cancelled()
        assert owner is not None
        assert owner.cancelled()
        assert case.service.scheduler is case.service.execution is None
