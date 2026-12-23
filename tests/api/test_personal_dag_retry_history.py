from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.tables import attempt, attempt_dispatcher
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import SINGLE_RETRY, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["config_error", "closed_at", "evidence"])
async def test_tampered_retry_is_never_dispatched_after_restart(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, fault: str
) -> None:
    flow = Workflow(
        storage_dir, api_capture, preparer, {"b": [{}, {"text": "unreachable"}]}
    )
    async with flow.serve(SINGLE_RETRY, stop_after="b") as (_, database):
        await flow.until("b")
        async with database.transaction() as writer:
            if fault == "config_error":
                await writer.execute(
                    update(attempt)
                    .where(attempt.c.number == 1)
                    .values(error_class=fault)
                )
            else:
                first = (
                    select(attempt.c.id).where(attempt.c.number == 1).scalar_subquery()
                )
                await writer.execute(
                    update(attempt_dispatcher)
                    .where(attempt_dispatcher.c.attempt_id == first)
                    .values({fault: None})
                )
            queued = (
                await writer.execute(select(attempt.c.id).where(attempt.c.number == 2))
            ).scalar_one()
    flow.turns.clear()
    flow.claims.clear()

    async with flow.serve(until_polled=queued) as (_, database):
        async with database.read_transaction() as reader:
            granted = await reader.scalar(
                select(attempt_dispatcher.c.id).where(
                    attempt_dispatcher.c.attempt_id == queued
                )
            )
            status = await reader.scalar(
                select(attempt.c.status).where(attempt.c.id == queued)
            )

    assert granted is None
    assert status == "created"
    assert not flow.turns
    assert not flow.claims
