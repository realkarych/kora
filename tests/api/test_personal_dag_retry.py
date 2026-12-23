from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import RETRY, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_retry_only_b_after_restart(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "a": [{"text": "A"}],
            "b": [{}, {"text": "B"}],
            "c": [{"text": "C"}],
            "publish": [{"text": "done"}],
        },
    )

    async with flow.serve(RETRY, stop_after="b"):
        await flow.until("b")
    async with flow.serve() as (client, database):
        states = await flow.finished(database)
        result = (await client.get_run_result("default", flow.run_id)).response
        cost = (await client.get_run_cost("default", flow.run_id)).response
        events = (await client.list_run_events("default", flow.run_id)).response.items
        versions = (
            await client.list_run_artifacts("default", flow.run_id)
        ).response.items
        summaries = {
            item.node_path: item
            for item in versions
            if item.type_name == "StructuredOutput"
        }
        lineage = (
            await client.get_artifact_lineage(
                "default", summaries["merge"].id, direction="upstream"
            )
        ).response.items

    assert states["b"] == ("succeeded", 2)
    assert (
        states["a"]
        == states["c"]
        == states["merge"]
        == states["publish"]
        == ("succeeded", 1)
    )
    assert states["review"] == ("skipped", 0)
    assert result.output == {"text": "done"}
    assert cost.token_totals.input_tokens == 250
    assert len(result.usage) == 4
    attempts = next(item.attempts for item in cost.nodes if item.node_path == "b")
    assert [
        (item.kind, item.attempt_id, item.reason)
        for item in reversed(events)
        if item.node_path == "b"
        and item.kind in ("node.queued", "attempt.failed", "node.failed")
    ] == [
        ("node.queued", attempts[0].attempt_id, None),
        ("attempt.failed", attempts[0].attempt_id, "artifact_invalid"),
        ("node.queued", attempts[1].attempt_id, None),
    ]
    assert [(item.number, item.status) for item in attempts] == [
        (1, "failed"),
        (2, "succeeded"),
    ]
    assert summaries["b"].attempt_id == attempts[1].attempt_id
    assert all(item.attempt_id != attempts[0].attempt_id for item in versions)
    assert {edge.input_name: edge.consumed_artifact_version_id for edge in lineage} == {
        name: summaries[name].id for name in ("a", "b", "c")
    }
    assert len(versions) == 12
    assert len(flow.claims) == 7


@pytest.mark.asyncio
async def test_exhausted_b_stops_both_routes(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {"a": [{"text": "A"}], "b": [{}, {}], "c": [{"text": "C"}]},
    )

    async with flow.serve(RETRY) as (client, database):
        states = await flow.finished(database)
        details = await flow.conflict(client)
        versions = (
            await client.list_run_artifacts("default", flow.run_id)
        ).response.items

    assert states["b"] == ("failed", 2)
    assert all(
        states[name] == ("upstream_failed", 0)
        for name in ("merge", "gate", "publish", "review")
    )
    assert {item.node_path for item in versions} == {"split", "a", "c"}
    assert details["failure_reason"] == "artifact_invalid"
