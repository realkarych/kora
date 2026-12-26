from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import COMMAND, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [True, False])
async def test_builtin_honors_retry_selection(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    selected: bool,
) -> None:
    source = (
        COMMAND
        if selected
        else COMMAND.replace(
            "RetryOn.COMMAND_FAILED, RetryOn.ARTIFACT_INVALID", "RetryOn.TIMEOUT"
        )
    )
    flow = Workflow(storage_dir, api_capture, preparer, {})
    count = 3 if selected else 1

    async with flow.serve(source) as (client, database):
        states = await flow.finished(database)
        details = await flow.conflict(client)
        outputs = (
            await client.list_run_artifacts("default", flow.run_id)
        ).response.items

    assert states == {"split": ("failed", count)}
    assert details["failure_reason"] in ("command_failed", "artifact_invalid")
    assert len(flow.claims) == count
    assert not outputs
