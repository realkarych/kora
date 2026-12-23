from pathlib import Path

import pytest
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.tables import node_instance
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import LOOP, Workflow
from tests.api.test_compare_matches import no_result

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_retried_child_exports_final_agent_result(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    source = (
        LOOP.split("    accept =")[0]
        .replace("then=accept,", 'then="$fail_attempt",')
        .replace('otherwise="$fail_attempt",', "otherwise=accept,")
        .replace('when="inputs.check.ok"', 'when="!inputs.check.ok"')
    )
    source += """
    accept = node.agent(
        "accept", harness="codex", prompt="accept", inputs={"note": draft.summary},
        output_schema=Note, retry={"max_attempts":2},
    )
    return {"result":accept.summary}


@graph(namespace="default", runtime="local")
def workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
"""
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"text": "seed"}],
            "draft": [{"text": "draft"}],
            "check": [{"ok": True}],
            "accept": [{}, {"text": "accepted"}],
        },
        harness="pi",
    )
    source = source.replace('harness="codex"', 'harness="pi"')

    async with flow.serve(source) as (client, database):
        states = await flow.finished(database)
        result = (await client.get_run_result("default", flow.run_id)).response
        cost = (await client.get_run_cost("default", flow.run_id)).response
        async with database.transaction() as writer:
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.node_path == "refine@1.gate")
                .values(branch_selection=[])
            )
        await no_result(client, flow.run_id, 503)

    assert states["refine@1.accept"] == ("succeeded", 2)
    assert not any("@2." in name for name in states)
    assert result.output == {"text": "accepted"}
    assert len(result.usage) == 4
    assert cost.token_totals.input_tokens == 250
