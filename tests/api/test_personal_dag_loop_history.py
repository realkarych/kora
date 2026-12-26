from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.tables import artifact_version, attempt, attempt_dispatcher, node_instance
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, Workflow

__all__ = ["api_capture", "preparer", "storage_dir"]

SIMPLE_LOOP = (
    LOOP.split("    seed =")[0]
    + """
    check = node.agent(
        "check", harness=Harness.CODEX, prompt="check",
        inputs=[Input("data", PARAMS)], output_schema=Check,
    )
    accept = node.agent(
        "accept", harness=Harness.CODEX, prompt="accept",
        inputs=[Input("data", PARAMS)], output_schema=Note,
    )
    branch(
        "gate", inputs=[Input("check", check.summary)], when="inputs.check.ok",
        then=accept, otherwise=FAIL_ATTEMPT,
    )
    return Export("result", accept.summary)


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
"""
)


@pytest.mark.asyncio
async def test_restart_rejects_empty_selection_after_successful_target(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "check": [{"ok": True}, {"ok": True}],
            "accept": [{"text": "ok"}, {"text": "extra"}],
        },
    )
    node = node_instance.c
    async with flow.serve(
        SIMPLE_LOOP, stop_after="refine@1.accept", pause_at="accept"
    ) as (_, database):
        await flow.until("refine@1.accept")
        async with database.transaction() as writer:
            before = {
                path: status
                for path, status in await writer.execute(
                    select(node.node_path, node.status)
                )
            }
            original = await writer.scalar(
                select(node.branch_selection).where(node.node_path == "refine@1.gate")
            )
            await writer.execute(
                update(node_instance)
                .where(node.node_path == "refine@1.gate")
                .values(branch_selection=[])
            )
    flow.turns.clear()
    flow.claims.clear()

    async with flow.serve(until_swept=True) as (_, database):
        async with database.read_transaction() as reader:
            iteration = await reader.scalar(
                select(node.subgraph_attempt).where(node.node_path == "refine")
            )
            grants = await reader.scalar(
                select(attempt_dispatcher.c.id)
                .join(attempt, attempt.c.id == attempt_dispatcher.c.attempt_id)
                .join(node_instance, node.id == attempt.c.node_instance_id)
                .where(node.subgraph_attempt == 2)
            )
            child = await reader.scalar(
                select(node.id).where(node.node_path.like("refine@2.%"))
            )

    assert before["refine"] == "running"
    assert before["refine@1.accept"] == "succeeded"
    assert original == ["accept"]
    assert iteration == 1
    assert child is None
    assert grants is None
    assert not flow.claims
    assert not flow.turns


@pytest.mark.asyncio
async def test_replay_refuses_published_output_on_rejected_route(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {"check": [{"ok": False}, {"ok": True}], "accept": [{"text": "ok"}]},
    )
    node = node_instance.c
    async with flow.serve(SIMPLE_LOOP) as (client, database):
        states = await flow.finished(database)
        result = (await client.get_run_result("default", flow.run_id)).response
        async with database.transaction() as writer:
            rejected = await writer.scalar(
                select(node.id).where(node.node_path == "refine@1.accept")
            )
            output = (
                (
                    await writer.execute(
                        select(artifact_version)
                        .join(node_instance)
                        .where(
                            node.node_path == "refine@2.accept",
                            artifact_version.c.type_name == "StructuredOutput",
                        )
                    )
                )
                .mappings()
                .one()
            )
            await writer.execute(
                insert(artifact_version).values(
                    {
                        **output,
                        "id": "01HQ3FT4CT96KF6XQ0K7BWYZDR",
                        "node_instance_id": rejected,
                        "attempt_id": None,
                    }
                )
            )

        with pytest.raises(ApiError) as refused:
            await client.get_run_result("default", flow.run_id)

    assert states["refine@1.accept"] == ("cancelled", 0)
    assert result.output == {"text": "ok"}
    assert refused.value.status == 503
