from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.tables import attempt, attempt_dispatcher
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import SINGLE_RETRY, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["closed_at", "evidence", "unbound"])
async def test_retry_replay_requires_bound_dispatcher_closure(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, fault: str
) -> None:
    flow = Workflow(storage_dir, api_capture, preparer, {"b": [{}, {"text": "ok"}]})
    first = select(attempt.c.id).where(attempt.c.number == 1).scalar_subquery()
    grant = attempt_dispatcher.c
    async with flow.serve(SINGLE_RETRY) as (client, database):
        await flow.finished(database)
        result = (await client.get_run_result("default", flow.run_id)).response
        async with database.transaction() as writer:
            change = update(attempt_dispatcher).where(grant.attempt_id == first)
            if fault == "unbound":
                other = await writer.scalar(
                    select(grant.evidence).where(grant.attempt_id != first)
                )
                change = change.values(evidence=other)
            else:
                change = change.values({fault: None})
            await writer.execute(change)

        with pytest.raises(ApiError) as refused:
            await client.get_run_result("default", flow.run_id)

    assert result.output == {"text": "ok"}
    assert refused.value.status == 503
