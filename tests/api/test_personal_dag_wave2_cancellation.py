import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.tables import attempt_dispatcher, wait
from kora.models.run_cancellation import CancelRunRequest
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, RETRY, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [True, False])
async def test_cancel_stops_expansion_and_releases_every_grant(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, loop: bool
) -> None:
    barrier = storage_dir / "started"
    barrier.mkdir()
    source = LOOP if loop else RETRY
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"text": "seed"}],
            "draft": [{"text": "stop"}],
            "a": [{"text": "A"}],
            "b": [{}, {"text": "B"}],
            "c": [{"text": "C"}],
        },
        barrier=(str(barrier), 2),
        blocked="draft" if loop else "b",
    )
    path = "refine@1.draft" if loop else "b"
    updated = None

    async with flow.serve(source) as (client, database):
        if not loop:
            await flow.until("b")
        while not any(barrier.iterdir()):
            await asyncio.sleep(0.01)
        preview = (
            await client.preview_run_cancellation("default", flow.run_id)
        ).response
        try:
            await client.cancel_run(
                "default", flow.run_id, CancelRunRequest(revision=preview.revision)
            )
        except ApiError as error:
            if error.status != 409 or error.code != "API006":
                raise
            updated = (
                await client.preview_run_cancellation("default", flow.run_id)
            ).response
            await client.cancel_run(
                "default", flow.run_id, CancelRunRequest(revision=updated.revision)
            )
        (barrier / "release").touch()
        await flow.until(path)
        states = await flow.finished(database)
        details = await flow.conflict(client)
        async with database.read_transaction() as reader:
            grants = await reader.scalar(
                select(attempt_dispatcher.c.id).where(
                    attempt_dispatcher.c.closed_at.is_(None)
                )
            )
            waits = await reader.scalar(
                select(wait.c.id).where(wait.c.status == "open")
            )

    assert updated is None or updated.revision != preview.revision
    assert details["reason"] == "run_cancelled"
    assert states[path] == ("cancelled", 1 if loop else 2)
    assert states["publish"] == ("cancelled", 0)
    assert not any("@2." in name for name in states)
    assert grants is None
    assert waits is None
